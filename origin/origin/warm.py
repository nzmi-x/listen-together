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
import re
import time
from collections import OrderedDict, deque
from pathlib import Path

from .cache import DownloadError
from .resolver import NoProvider, Track

log = logging.getLogger("origin.warm")

WORKERS = 2
MAX_TRIES = 3
RETRY_BACKOFF_S = 20  # attempt gaps 20s/40s: span a provider circuit-breaker window (60s) instead of burning all tries inside it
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


FAILED_TTL_S = 24 * 3600  # a failed job becomes retryable again after this, instead of skipped_same forever
SAVE_DEBOUNCE_S = 0.5


def qhash(title: str, artist: str, duration_ms=None, isrc: str | None = None) -> str:
    norm = [" ".join(title.casefold().split()), " ".join(artist.casefold().split()),
            int(duration_ms or 0), (isrc or "").upper()]
    return hashlib.sha256(json.dumps(norm).encode()).hexdigest()[:32]


# YouTube video items reach the warmer with byline junk in the fields ("Alphaville · 253K views ·
# 1.3K likes", titles like "Song (Official Music Video)"): matchers compare artist/title literally,
# so the junk turns good tracks into no-match (and can match a wrong recording). Strip it at intake.
_STATS_SUFFIX = re.compile(r"\s*·\s*[\d.,]+\s*[KMB]?\s*(views?|likes?|subscribers?)\b.*$", re.I)
_TITLE_SUFFIX = re.compile(
    r"\s*[\(\[]\s*(official\s+)?(music\s+video|lyric\s+video|lyrics\s+video|video|audio|mv|visualizer|hd|4k)\s*[\)\]]\s*$", re.I)


def _clean_artist(artist: str) -> str:
    return _STATS_SUFFIX.sub("", artist).strip() or artist


def _clean_title(title: str) -> str:
    prev = None
    while prev != title:
        prev, title = title, _TITLE_SUFFIX.sub("", title).strip()
    return title or prev or title


def clean(raw) -> dict | None:
    """A metadata-only job from one request item, or None if it is unusable (or tries to carry a key/URL)."""
    if not isinstance(raw, dict) or any(f in raw for f in _FORBIDDEN):
        return None
    title, artist = raw.get("title"), raw.get("artist")
    if not (isinstance(title, str) and isinstance(artist, str) and title.strip() and artist.strip()):
        return None
    job = {"title": _clean_title(title.strip()[:300]), "artist": _clean_artist(artist.strip()[:300])}
    if isinstance(raw.get("album"), str):
        job["album"] = raw["album"][:300]
    d = raw.get("durationMs")
    if isinstance(d, int) and not isinstance(d, bool) and d >= 0:
        job["durationMs"] = d
    if isinstance(raw.get("isrc"), str) and raw["isrc"].strip():
        job["isrc"] = raw["isrc"].strip()[:32]
    job["h"] = qhash(job["title"], job["artist"], job.get("durationMs"), job.get("isrc"))
    job["tries"] = 0
    return job


class QueueFull(Exception):
    pass


class Warmer:
    def __init__(self, cache, match, resolver, client, path: Path | None = None, limit: int | None = None,
                 retry_backoff_s: float | None = None):
        """`match(title, artist, duration_ms, isrc, exclude_providers) -> {"key": ...} | None`;
        `resolver`/`client` are callables returning the live Resolver / httpx client (created lazily by the app).
        `retry_backoff_s` overrides the retry gap (LISTEN_WARM_BACKOFF_S env, else RETRY_BACKOFF_S; tests pass 0)."""
        self.cache, self.match, self._resolver, self._client = cache, match, resolver, client
        if retry_backoff_s is None:
            try:
                retry_backoff_s = float(os.environ.get("LISTEN_WARM_BACKOFF_S", RETRY_BACKOFF_S))
            except ValueError:
                retry_backoff_s = RETRY_BACKOFF_S
        self._retry_backoff_s = retry_backoff_s
        self._breaker_poll_s = 2.0   # while every provider circuit is open, wait instead of burning tries
        try:
            self._match_gap_s = float(os.environ.get("LISTEN_MATCH_GAP_S", 0.5))
        except ValueError:
            self._match_gap_s = 0.5
        self._match_gate = asyncio.Lock()
        self._last_match_at = 0.0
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
        self._dirty = False
        self._save_task: asyncio.Task | None = None
        self._load()

    # ---- persistence -----------------------------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            d = json.loads(self.path.read_text())
            self.pending = deque()
            for j in d.get("queue", []):
                if isinstance(j, dict) and "title" in j and "artist" in j:
                    j["h"] = qhash(j["title"], j["artist"], j.get("durationMs"), j.get("isrc"))
                    j.pop("retry_at", None)  # monotonic deadlines do not survive a reboot; run due
                    self.pending.append(j)
            now = time.time()
            self.failed = OrderedDict()
            for h, v in d.get("failed", {}).items():
                if not isinstance(v, dict):
                    continue
                job = v.get("job") or {}
                if isinstance(job, dict) and "title" in job and "artist" in job:
                    h = qhash(job["title"], job["artist"], job.get("durationMs"), job.get("isrc"))
                v.setdefault("at", now)  # legacy rows: retryable 24h after load, not instantly
                self.failed[h] = v
            self.done = OrderedDict((h, k) for h, k in d.get("done", {}).items() if isinstance(k, str))
            # legacy done hashes (title+artist only) simply age out; new hashes are computed per job
            self.bytes, self.ok = int(d.get("bytes", 0)), int(d.get("ok", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _snapshot(self) -> dict:
        return {"queue": [*self.active.values(), *self.pending], "failed": dict(self.failed),
                "done": dict(self.done), "bytes": self.bytes, "ok": self.ok}

    def _save_sync(self, data: dict) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, separators=(",", ":")))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("could not persist warm queue: %s", type(e).__name__)

    def save(self) -> None:
        """Mark dirty and schedule a coalesced write (debounced, off the event loop). stop()/flush_save() force it."""
        if self.path is None:
            return
        self._dirty = True
        if self._save_task is None or self._save_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.flush_save()  # no loop (tests/embedders): write now
                return
            self._save_task = loop.create_task(self._save_later())

    async def _save_later(self) -> None:
        try:
            await asyncio.sleep(SAVE_DEBOUNCE_S)
            if self._dirty:
                self._dirty = False
                data = self._snapshot()
                await asyncio.to_thread(self._save_sync, data)
        except asyncio.CancelledError:
            pass

    def flush_save(self) -> None:
        """Synchronous final write (used by stop() and when no event loop is running)."""
        task, self._save_task = self._save_task, None
        if task is not None and not task.done():
            task.cancel()
        if self._dirty:
            self._dirty = False
            self._save_sync(self._snapshot())

    # ---- API ---------------------------------------------------------------------------------------------
    def _failed_expired(self, h: str) -> bool:
        v = self.failed.get(h)
        if v is None:
            return False
        at = v.get("at")
        if at is None or time.time() - at >= FAILED_TTL_S:
            self.failed.pop(h, None)
            return True
        return False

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
            still_failed = h in self.failed and not self._failed_expired(h)
            if (h in queued_now or h in self.active or still_failed or any(j["h"] == h for j in self.pending)
                    or (key is not None and self.cache.get(key) is not None)):
                same += 1
                continue
            if len(self.pending) >= self.limit:  # per-item check: a batch must never overshoot the cap
                if queued:
                    self._dirty = True; self.flush_save(); self._wake.set()
                raise QueueFull
            self.done.pop(h, None)  # it was warmed but evicted since: fetch again
            self.pending.append(job)
            queued_now.add(h)
            queued += 1
        if queued:
            self._dirty = True
            self.flush_save()  # one sync write per POST batch (not per job); run_job completions stay debounced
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
    async def _wait_providers(self, timeout_s: float = 180.0) -> None:
        """Pause while EVERY provider circuit is open. Failing jobs into an open breaker burns their
        retries instantly (searches return nothing in ms), and the retry burst re-opens the breaker
        the moment it half-expires — a few hundred queued jobs can wipe themselves out in a minute.
        Waiting costs one worker-turn; the other worker draining real downloads is unaffected in
        practice because downloads only start after a successful search."""
        r = self._resolver()
        names = [p.name for p in getattr(r, "providers", [])]
        if not names:
            return
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s:
            def _open(n: str) -> bool:
                return r.circuit_open(n) is not None
            # qobuz+netease both open is enough to pause: mono answering empty (its soft-throttle
            # shape) must not let the queue burst through two open breakers.
            both_main_open = {"qobuz", "netease"} <= set(names) and _open("qobuz") and _open("netease")
            if not both_main_open and any(not _open(n) for n in names):
                return
            await asyncio.sleep(self._breaker_poll_s)

    async def process(self, job: dict) -> tuple[str | None, int, str]:
        """(key, bytes, "") on success; (key|None, 0, reason) on failure; (key, 0, "cached") when already cached.

        A reason starting with "!" is permanent (a wrong-format body): the job is not retried.
        A failed download (dead signed URL, cut connection) excludes that provider and re-matches:
        another provider's copy of the same track is worth more than retrying the dead key."""
        t0 = time.monotonic()
        excluded: set[str] = set()
        last_why = "no match"
        for _round in range(3):
            await self._wait_providers()
            # Global match pacing: a queue of fast-failing jobs otherwise bursts hundreds of
            # searches a minute into the providers, reopening breakers and drawing empty
            # (soft-throttled) mono results. Downloads dominate real work, so this costs nothing.
            async with self._match_gate:
                gap_wait = self._last_match_at + self._match_gap_s - time.monotonic()
                if gap_wait > 0:
                    await asyncio.sleep(gap_wait)
                self._last_match_at = time.monotonic()
            try:
                row = await self.match(job["title"], job["artist"], job.get("durationMs"), job.get("isrc"),
                                       exclude_providers=frozenset(excluded))
            except Exception as e:
                return None, 0, f"match error: {type(e).__name__}"
            if not row:
                return None, 0, last_why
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
                last_why = ("" if e.transient else "!") + f"{e.kind}: {e.detail} (bytes={e.bytes} ms={e.ms}{where})"
                excluded.add(prov)
                continue
            except NoProvider as e:
                return key, 0, "unresolvable: " + "; ".join(f"{t['provider']}: {t['error']}" for t in e.tried)[:300]
            except Exception as e:
                return key, 0, f"download error: {type(e).__name__}: {str(e)[:120]}"
            finally:
                self._busy.discard(key)
            size = path.stat().st_size
            log.info("warmed key=%s bytes=%d ms=%d", key, size, int((time.monotonic() - t0) * 1000))
            return key, size, ""
        return None, 0, last_why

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
                # Back off before the next try: provider breakers open for ~60s on a 429, and burning
                # all tries inside that window parks perfectly matchable tracks as "no match". The
                # worker skips not-yet-due jobs (retry_at) instead of sleeping on this one.
                job["retry_at"] = time.monotonic() + self._retry_backoff_s * (2 ** (job["tries"] - 1))
                self.pending.append(job)
            else:
                log.warning("warm gave up title=%r artist=%r reason=%s", job["title"], job["artist"], why)
                self.failed[h] = {"job": job, "reason": why, "at": time.time()}
                while len(self.failed) > FAILED_KEEP:
                    self.failed.popitem(last=False)
        self.save()

    async def _worker(self) -> None:
        while True:
            due = bool(self.pending) and self.pending[0].get("retry_at", 0) <= time.monotonic()
            if not due:
                wait_s: float | None = None
                if self.pending:
                    wait_s = max(0.05, min(self.pending[0].get("retry_at", 0) - time.monotonic(), 30))
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait_s)
                except TimeoutError:
                    pass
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
        self.flush_save()
