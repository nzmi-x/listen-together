"""Last-resort, LOSSY source: YouTube Music keys resolved to a direct googlevideo URL by running yt-dlp.

Never a lossless source. The Resolver consults it only after every lossless provider has failed for a key, and
only when the caller explicitly allows lossy bytes (/stream, /audio). /match, the warmer, the cache and ingest
never pass that flag, so they never reach this module.

Keys: "ytm:track:<videoId>" and "ytm:<videoId>" (11-char YouTube id). Nothing is downloaded: the URL is handed
back (cached in memory per video id for URL_TTL_S, since googlevideo URLs expire) and the bytes are fetched by
whoever plays them. googlevideo URLs are bound to the resolving host's IP, so remote clients need the /audio relay.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .resolver import NoProvider, Resolved, Track

log = logging.getLogger("origin.ytdlp")

NAME = "ytdlp"
TIMEOUT_S = 20.0
URL_TTL_S = 30 * 60
URL_CACHE_MAX = 512
META_NEG_TTL_S = 10 * 60   # a video whose metadata lookup failed is not retried for this long
META_NEG_MAX = 2048
STDERR_TAIL = 300
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
DEFAULT_BIN = "~/.local/bin/yt-dlp"

_KEY = re.compile(r"^ytm:(?:track:)?([A-Za-z0-9_-]{11})$")

# (argv, timeout_s) -> (returncode, stdout, stderr). Raises TimeoutError on timeout and
# FileNotFoundError / PermissionError when the binary cannot be run.
Runner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]


def video_id(key: str) -> str | None:
    """The YouTube video id of a "ytm:track:<id>" / "ytm:<id>" key, else None."""
    m = _KEY.match(key)
    return m.group(1) if m else None


def is_ytm(key: str) -> bool:
    return key.startswith("ytm:")


def audio_format(url: str) -> str:
    """"webm" / "mp4" / "unknown" from the googlevideo `mime=` parameter (no probe of the bytes)."""
    mime = (parse_qs(urlsplit(url).query).get("mime") or [""])[0]
    return {"audio/webm": "webm", "audio/mp4": "mp4"}.get(mime, "unknown")


async def subprocess_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """Run yt-dlp; on timeout the process is killed and reaped before TimeoutError propagates."""
    if not os.access(argv[0], os.X_OK) or not Path(argv[0]).is_file():
        raise FileNotFoundError(argv[0])
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:  # timeout or cancellation: never leave a yt-dlp running
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


class YtDlpProvider:
    """Resolves YouTube Music keys through yt-dlp. Not a `Provider`: it has no search and serves no lossless."""

    name = NAME
    lossless = False

    def __init__(self, bin: str | None = None, runner: Runner | None = None, clock=time.monotonic,
                 timeout: float = TIMEOUT_S, ttl: float = URL_TTL_S):
        self.bin = os.path.expanduser(bin or os.environ.get("YTDLP_BIN") or DEFAULT_BIN)
        self.runner = runner or subprocess_runner
        self.clock, self.timeout, self.ttl = clock, timeout, ttl
        self._urls: OrderedDict[str, tuple[float, str]] = OrderedDict()  # video id -> (resolved at, url)
        self._inflight: dict[str, asyncio.Future] = {}
        self._meta_failed: OrderedDict[str, float] = OrderedDict()  # video id -> when its lookup failed
        self._meta_inflight: dict[str, asyncio.Future] = {}  # video id -> shared in-flight metadata lookup

    def accepts(self, key: str) -> bool:
        return is_ytm(key)

    def _fail(self, key: str, error: str) -> NoProvider:
        return NoProvider(key, [{"provider": self.name, "error": error}])

    async def resolve_key(self, key: str) -> Resolved:
        """Direct audio URL for `key`, or NoProvider (with the reason in `tried`)."""
        vid = video_id(key)
        if vid is None:
            raise self._fail(key, "not a YouTube Music key (want ytm:track:<11-char id>)")
        hit = self._urls.get(vid)
        if hit and self.clock() - hit[0] < self.ttl:
            return self._resolved(key, hit[1])
        if (fut := self._inflight.get(vid)) is not None:  # same id already being resolved: share that run
            return self._resolved(key, await asyncio.shield(fut))
        fut = asyncio.get_running_loop().create_future()
        self._inflight[vid] = fut
        task = asyncio.ensure_future(self._run(key, vid))

        def _done(t: asyncio.Task) -> None:
            self._inflight.pop(vid, None)
            if t.cancelled():
                fut.cancel()
                return
            exc = t.exception()
            if exc is not None:
                fut.set_exception(exc)
                fut.exception()  # mark retrieved: no "never retrieved" warning when nobody else was waiting
            else:
                fut.set_result(t.result())
        task.add_done_callback(_done)
        url = await asyncio.shield(fut)  # cancelling this caller must not cancel the shared run for waiters
        self._urls[vid] = (self.clock(), url)
        self._urls.move_to_end(vid)
        while len(self._urls) > URL_CACHE_MAX:
            self._urls.popitem(last=False)
        return self._resolved(key, url)

    def _meta_fail(self, vid: str) -> None:
        self._meta_failed[vid] = self.clock()
        self._meta_failed.move_to_end(vid)
        while len(self._meta_failed) > META_NEG_MAX:
            self._meta_failed.popitem(last=False)

    async def fetch_metadata(self, key: str) -> Track | None:
        """Title / artist / duration of a ytm key via one bounded `yt-dlp -J` run, or None.

        One attempt, `self.timeout` seconds. Any failure is negative-cached per video id for META_NEG_TTL_S so a
        dead video costs no subprocess on later requests. Concurrent calls for one id share a single run.
        The artist may be "" when the uploader has none."""
        vid = video_id(key)
        if vid is None:
            return None
        failed = self._meta_failed.get(vid)
        if failed is not None and self.clock() - failed < META_NEG_TTL_S:
            return None
        if (fut := self._meta_inflight.get(vid)) is not None:
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._meta_inflight[vid] = fut
        task = asyncio.ensure_future(self._fetch_metadata(key, vid))

        def _done(t: asyncio.Task) -> None:
            self._meta_inflight.pop(vid, None)
            if t.cancelled():
                fut.cancel()
                return
            exc = t.exception()
            if exc is not None:
                fut.set_exception(exc)
                fut.exception()
            else:
                fut.set_result(t.result())
        task.add_done_callback(_done)
        return await asyncio.shield(fut)

    async def _fetch_metadata(self, key: str, vid: str) -> Track | None:
        argv = [self.bin, "-q", "--no-warnings", "--no-playlist", "-J", f"https://music.youtube.com/watch?v={vid}"]
        t0 = time.monotonic()
        try:
            code, out, _err = await self.runner(argv, self.timeout)
            info = json.loads(out) if code == 0 else None
        except (OSError, ValueError):
            info = None
        if not isinstance(info, dict):
            log.warning("ytdlp metadata id=%s failed", vid)
            self._meta_fail(vid)
            return None
        title = str(info.get("track") or info.get("title") or "").strip()
        artist = ""
        for f in ("artist", "creator", "uploader", "channel"):
            artist = re.sub(r"\s*-\s*Topic\s*$", "", str(info.get(f) or ""), flags=re.IGNORECASE).strip()
            if artist:
                break
        if not title:
            log.warning("ytdlp metadata id=%s has no title", vid)
            self._meta_fail(vid)
            return None
        dur = info.get("duration")
        ms = int(dur * 1000) if isinstance(dur, (int, float)) and dur > 0 else None
        log.info("ytdlp metadata recovered id=%s title=%r artist=%r ms=%d", vid, title, artist,
                 (time.monotonic() - t0) * 1000)
        return Track(key=key, provider="ytm", id=vid, title=title, artist=artist, album="",
                     duration_ms=ms)

    def _resolved(self, key: str, url: str) -> Resolved:
        return Resolved(url=url, headers={"User-Agent": UA}, provider=self.name, key=key)

    async def _run(self, key: str, vid: str) -> str:
        argv = [self.bin, "-q", "--no-warnings", "--no-playlist", "-f", "bestaudio", "-g",
                f"https://music.youtube.com/watch?v={vid}"]
        t0 = time.monotonic()
        try:
            code, out, err = await self.runner(argv, self.timeout)
        except TimeoutError:
            log.warning("ytdlp resolve key=%s timeout after %.0fs", key, self.timeout)
            raise self._fail(key, f"yt-dlp timed out after {self.timeout:g}s") from None
        except OSError:
            log.warning("ytdlp unavailable: %s is not an executable file", self.bin)
            raise self._fail(key, "yt-dlp unavailable") from None
        ms = (time.monotonic() - t0) * 1000
        if code != 0:
            tail = " ".join(err.split())[-STDERR_TAIL:]
            log.warning("ytdlp resolve key=%s exit=%d ms=%d", key, code, ms)
            raise self._fail(key, f"yt-dlp exit {code}" + (f": {tail}" if tail else ""))
        url = next((ln.strip() for ln in out.splitlines() if ln.strip().startswith("https://")), None)
        if url is None:
            log.warning("ytdlp resolve key=%s no url in output ms=%d", key, ms)
            raise self._fail(key, "yt-dlp printed no URL")
        log.info("ytdlp resolve key=%s host=%s ms=%d", key, urlsplit(url).hostname or "?", ms)
        return url
