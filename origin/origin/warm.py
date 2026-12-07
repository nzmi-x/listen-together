"""Background warmer: phones send saved-playlist metadata, the origin pre-downloads verified lossless copies.

Only metadata is accepted (never keys or URLs). Jobs run FIFO, WORKERS at a time:
  match (the /match logic) -> skip if cached -> download through Cache.prefetch (resolve + FLAC check + blob +
  index entry) -> record bytes and outcome.
A job that fails is retried at the back of the queue, MAX_TRIES attempts in all, then parked in the failed set.
The queue (active + pending), failed set and done map persist to a JSON file, so a restart loses nothing.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict, deque
from pathlib import Path

from .cache import DownloadError
from .resolver import NoProvider, Track

log = logging.getLogger("origin.warm")

WORKERS = 2
MAX_TRIES = 3
MAX_PER_CALL = 200
DEFAULT_MAX_PENDING = 5000
DONE_KEEP = 50_000
FAILED_KEEP = 5000
_FORBIDDEN = ("key", "keys", "url", "uri", "urls", "href", "src")


def max_pending() -> int:
    try:
        return max(int(os.environ.get("LISTEN_WARM_MAX", DEFAULT_MAX_PENDING)), 1)
    except ValueError:
        return DEFAULT_MAX_PENDING


def qhash(title: str, artist: str) -> str:
    norm = [" ".join(title.casefold().split()), " ".join(artist.casefold().split())]
    return hashlib.sha256(json.dumps(norm).encode()).hexdigest()[:32]


def clean(raw) -> dict | None:
    """A metadata-only job from one request item, or None if it is unusable (or tries to carry a key/URL)."""
    if not isinstance(raw, dict) or any(f in raw for f in _FORBIDDEN):
        return None
    title, artist = raw.get("title"), raw.get("artist")
    if not (isinstance(title, str) and isinstance(artist, str) and title.strip() and artist.strip()):
        return None
    job = {"title": title.strip()[:300], "artist": artist.strip()[:300]}
    if isinstance(raw.get("album"), str):
        job["album"] = raw["album"][:300]
    d = raw.get("durationMs")
    if isinstance(d, int) and not isinstance(d, bool) and d >= 0:
        job["durationMs"] = d
    if isinstance(raw.get("isrc"), str) and raw["isrc"].strip():
        job["isrc"] = raw["isrc"].strip()[:32]
    job["h"] = qhash(job["title"], job["artist"])
    job["tries"] = 0
    return job


class QueueFull(Exception):
    pass


class Warmer:
    def __init__(self, cache, match, resolver, client, path: Path | None = None, limit: int | None = None):
        """`match(title, artist, duration_ms, isrc) -> {"key": ...} | None`; `resolver`/`client` are callables
        returning the live Resolver / httpx client (they are created lazily by the app)."""
        self.cache, self.match, self._resolver, self._client = cache, match, resolver, client
        self.path = Path(path) if path else None
        self.limit = limit or max_pending()
        self.pending: deque[dict] = deque()
        self.active: dict[str, dict] = {}                    # hash -> job being worked on
        self.failed: OrderedDict[str, dict] = OrderedDict()  # hash -> {job, reason}
        self.done: OrderedDict[str, str] = OrderedDict()     # hash -> matched key
        self.bytes = 0
        self.ok = 0
        self.skipped_cached = 0
        self._busy: set[str] = set()                         # keys being downloaded right now
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._load()

    # ---- persistence -----------------------------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            d = json.loads(self.path.read_text())
            self.pending = deque(j for j in d.get("queue", []) if isinstance(j, dict) and "h" in j)
            self.failed = OrderedDict((h, v) for h, v in d.get("failed", {}).items() if isinstance(v, dict))
            self.done = OrderedDict((h, k) for h, k in d.get("done", {}).items() if isinstance(k, str))
            self.bytes, self.ok = int(d.get("bytes", 0)), int(d.get("ok", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def save(self) -> None:
        if self.path is None:
            return
        data = {"queue": [*self.active.values(), *self.pending], "failed": dict(self.failed),
                "done": dict(self.done), "bytes": self.bytes, "ok": self.ok}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, separators=(",", ":")))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("could not persist warm queue: %s", type(e).__name__)

    # ---- API ---------------------------------------------------------------------------------------------
    def enqueue(self, items: list) -> dict:
        if len(self.pending) >= self.limit:
            raise QueueFull
        queued = same = rejected = 0
        queued_now: set[str] = set()
        for raw in items:
            job = clean(raw)
            if job is None:
                rejected += 1
                continue
            h = job["h"]
            key = self.done.get(h)
            if (h in queued_now or h in self.active or h in self.failed or any(j["h"] == h for j in self.pending)
                    or (key is not None and self.cache.get(key) is not None)):
                same += 1
                continue
            self.done.pop(h, None)  # it was warmed but evicted since: fetch again
            self.pending.append(job)
            queued_now.add(h)
            queued += 1
        if queued:
            self.save()
            self._wake.set()
        return {"queued": queued, "skipped_same": same, "rejected": rejected}

    def status(self) -> dict:
        return {"queued": len(self.pending), "active": len(self.active), "done": self.ok,
                "failed": len(self.failed), "bytes": self.bytes, "cachedTracks": self.cache.count(),
                "cacheCapBytes": self.cache.max_bytes, "failedSamples": self.failed_samples()}

    def failed_samples(self, n: int = 10) -> list[dict]:
        """The most recent failures, readable without the journal: title, artist and why."""
        return [{"title": v["job"].get("title", ""), "artist": v["job"].get("artist", ""),
                 "reason": v.get("reason", "")} for v in list(self.failed.values())[-n:]][::-1]

    # ---- work --------------------------------------------------------------------------------------------
    async def process(self, job: dict) -> tuple[str | None, int, str]:
        """(key, bytes, "") on success; (key|None, 0, reason) on failure; (key, 0, "cached") when already cached.

        A reason starting with "!" is permanent (a wrong-format body): the job is not retried."""
        t0 = time.monotonic()
        try:
            row = await self.match(job["title"], job["artist"], job.get("durationMs"), job.get("isrc"))
        except Exception as e:
            return None, 0, f"match error: {type(e).__name__}"
        if not row:
            return None, 0, "no match"
        key = row["key"]
        if self.cache.get(key) is not None or key in self._busy:
            return key, 0, "cached"
        prov, _, tid = key.partition(":")
        meta = self._resolver().known(key)
        track = meta or Track(key=key, provider=prov, id=tid, title=job["title"], artist=job["artist"],
                              album=job.get("album", ""), duration_ms=job.get("durationMs") or 0)
        self._busy.add(key)
        try:
            path = await self.cache.prefetch_checked(track, self._resolver(), client=self._client())
        except asyncio.CancelledError:
            raise
        except DownloadError as e:
            where = f" host={e.host}" if e.host else ""
            return key, 0, ("" if e.transient else "!") + f"{e.kind}: {e.detail} (bytes={e.bytes} ms={e.ms}{where})"
        except NoProvider as e:
            return key, 0, "unresolvable: " + "; ".join(f"{t['provider']}: {t['error']}" for t in e.tried)[:300]
        except Exception as e:
            return key, 0, f"download error: {type(e).__name__}: {str(e)[:120]}"
        finally:
            self._busy.discard(key)
        size = path.stat().st_size
        log.info("warmed key=%s bytes=%d ms=%d", key, size, int((time.monotonic() - t0) * 1000))
        return key, size, ""

    async def run_job(self, job: dict) -> None:
        h = job["h"]
        self.active[h] = job
        try:
            key, size, why = await self.process(job)
        except asyncio.CancelledError:
            self.active.pop(h, None)
            self.pending.appendleft(job)  # not lost: the persisted queue keeps it for the next start
            self.save()
            raise
        self.active.pop(h, None)
        if not why or why == "cached":
            if why:
                self.skipped_cached += 1
                log.info("warm skipped key=%s (already cached)", key)
            else:
                self.ok += 1
                self.bytes += size
            self.done[h] = key
            while len(self.done) > DONE_KEEP:
                self.done.popitem(last=False)
        else:
            permanent = why.startswith("!")
            why = why.lstrip("!")
            job["tries"] = MAX_TRIES if permanent else job.get("tries", 0) + 1
            if job["tries"] < MAX_TRIES:
                log.info("warm failed (try %d/%d) title=%r reason=%s", job["tries"], MAX_TRIES, job["title"], why)
                self.pending.append(job)
            else:
                log.warning("warm gave up title=%r artist=%r reason=%s", job["title"], job["artist"], why)
                self.failed[h] = {"job": job, "reason": why}
                while len(self.failed) > FAILED_KEEP:
                    self.failed.popitem(last=False)
        self.save()

    async def _worker(self) -> None:
        while True:
            if not self.pending:
                self._wake.clear()
                if not self.pending:
                    await self._wake.wait()
                continue
            await self.run_job(self.pending.popleft())
            if self.pending:
                self._wake.set()

    def start(self) -> None:
        if not self._tasks:
            self._tasks = [asyncio.create_task(self._worker(), name=f"warm-{i}") for i in range(WORKERS)]
            if self.pending:
                self._wake.set()

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.save()
