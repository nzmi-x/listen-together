"""Content-addressed file cache with LRU eviction (default ceiling 20 GiB)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import flac

log = logging.getLogger("origin.cache")
DEFAULT_MAX_BYTES = 20 * 1024**3
PROBE_BYTES = 64 * 1024


def default_root() -> Path:
    return Path.home() / ".cache" / "listen-together"


class DownloadError(Exception):
    """A download that did not produce a complete, verified FLAC. `kind` says why; `transient` allows a retry."""

    def __init__(self, kind: str, detail: str = "", *, transient: bool = False, bytes: int = 0, ms: int = 0,
                 host: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind, self.detail, self.transient, self.bytes, self.ms, self.host = kind, detail, transient, bytes, ms, host


class Cache:
    """Blobs live at <root>/blobs/<sha256>; index.json maps track key -> digest.

    Recency is the blob's mtime (touched on every get), so LRU survives restarts.
    """

    def __init__(self, root: Path | None = None, max_bytes: int = DEFAULT_MAX_BYTES):
        self.root = Path(root) if root else default_root()
        self.max_bytes = max_bytes
        # download budgets: connect, a body that stops delivering, and the whole body (83 MB took 30-215 s live)
        self.connect_timeout, self.read_timeout, self.total_timeout = 10.0, 60.0, 900.0
        self.retry_delay = 1.0
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self._index_path = self.root / "index.json"
        self._lock = threading.Lock()
        # digests that eviction must never delete (the library registers its own here)
        self.protected: Callable[[], set[str]] = lambda: set()
        self._index: dict[str, str] = {}
        for stale in self.blobs.glob(".*.part"):  # a download cut short by a crash or restart
            stale.unlink(missing_ok=True)
        if self._index_path.exists():
            try:
                self._index = json.loads(self._index_path.read_text())
            except (OSError, ValueError):
                self._index = {}

    def _save(self) -> None:
        tmp = self._index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._index))
        os.replace(tmp, self._index_path)

    def get(self, key: str) -> Path | None:
        with self._lock:
            digest = self._index.get(key)
            if not digest:
                return None
            p = self.blobs / digest
            if not p.exists():
                self._index.pop(key, None)
                return None
            os.utime(p, (time.time(), time.time()))
            return p

    def count(self) -> int:
        """Tracks (keys) with a cached copy."""
        with self._lock:
            return len(self._index)

    def size(self) -> int:
        return sum(p.stat().st_size for p in self.blobs.iterdir() if p.is_file() and p.suffix != ".part")

    def put(self, key: str, data: bytes) -> Path:
        digest = hashlib.sha256(data).hexdigest()
        p = self.blobs / digest
        if not p.exists():
            tmp = p.with_suffix(".part")
            tmp.write_bytes(data)
            os.replace(tmp, p)
        return self._adopt(key, digest, p)

    def _adopt(self, key: str, digest: str, p: Path) -> Path:
        with self._lock:
            now = time.time()
            os.utime(p, (now, now))
            self._index[key] = digest
            self._evict(keep=digest)
            self._save()
        return p

    def _evict(self, keep: str | None) -> None:
        files = sorted((f for f in self.blobs.iterdir() if f.is_file() and f.suffix != ".part"),
                       key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        protected = self.protected()
        for f in files:
            if total <= self.max_bytes:
                break
            if f.name == keep or f.name in protected:
                continue
            total -= f.stat().st_size
            f.unlink(missing_ok=True)
        live = {f.name for f in self.blobs.iterdir()}
        self._index = {k: d for k, d in self._index.items() if d in live}

    def blob(self, digest: str) -> Path | None:
        """Path of a blob by content digest (touches it for LRU), or None."""
        p = self.blobs / digest
        if not p.is_file():
            return None
        os.utime(p, (time.time(), time.time()))
        return p

    def trim(self) -> None:
        """Evict down to the ceiling now (protected blobs are skipped, so size may stay above it)."""
        with self._lock:
            self._evict(keep=None)
            self._save()

    async def download(self, url: str, headers: dict[str, str] | None = None, *,
                       client: httpx.AsyncClient | None = None) -> tuple[str, Path]:
        """Stream `url` into the blob store; returns (sha256 digest, path). No index entry, no eviction.

        Raises httpx.HTTPError on failure; the partial file is removed."""
        own = client is None
        http = client or httpx.AsyncClient(follow_redirects=True, timeout=60)
        tmp = self.blobs / f".dl-{uuid.uuid4().hex}.part"
        h = hashlib.sha256()
        try:
            with tmp.open("wb") as fh:
                async with http.stream("GET", url, headers=headers or {}) as r:
                    r.raise_for_status()
                    async for chunk in r.aiter_bytes(256 * 1024):
                        h.update(chunk)
                        fh.write(chunk)
            digest = h.hexdigest()
            dest = self.blobs / digest
            os.replace(tmp, dest)  # same content, same name: replacing is a no-op in effect
            return digest, dest
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            if own:
                await http.aclose()

    async def fetch_flac(self, url: str, headers: dict[str, str] | None = None, *,
                         client: httpx.AsyncClient) -> tuple[str, Path, int]:
        """GET `url` once, require "fLaC" in the first PROBE_BYTES, then stream the rest into the blob store.

        Returns (sha256 digest, blob path, bytes). Raises DownloadError with a precise kind: "timeout" (connect,
        stalled body for `read_timeout`, or the whole body over `total_timeout`), "http", "empty", "not_flac"
        (checked on the first 64 KiB, so a wrong format aborts immediately), "truncated" (fewer bytes than
        announced / connection cut), "network". A partial body is always discarded."""
        tmp = self.blobs / f".dl-{uuid.uuid4().hex}.part"
        h, n, expect = hashlib.sha256(), 0, None
        t0 = time.monotonic()
        timeout = httpx.Timeout(self.read_timeout, connect=self.connect_timeout)
        try:
            async with asyncio.timeout(self.total_timeout):
                with tmp.open("wb") as fh:
                    async with client.stream("GET", url, headers=headers or {}, timeout=timeout) as r:
                        if r.status_code >= 400:
                            raise DownloadError("http", f"HTTP {r.status_code}", transient=r.status_code >= 500
                                                or r.status_code == 429)
                        cl = r.headers.get("content-length")
                        expect = int(cl) if cl and cl.isdigit() and not r.headers.get("content-encoding") else None
                        it = r.aiter_bytes(PROBE_BYTES).__aiter__()  # small chunks: the magic check sees the first 64 KiB at once
                        head = b""
                        verified = False
                        while True:
                            try:
                                chunk = await asyncio.wait_for(it.__anext__(), self.read_timeout)
                            except StopAsyncIteration:
                                break
                            except asyncio.TimeoutError:
                                raise DownloadError("timeout", f"body stalled for {self.read_timeout:g}s",
                                                    transient=True)
                            n += len(chunk)  # bytes received (nothing is kept until the magic check passes)
                            if not verified:
                                head += chunk
                                if len(head) < PROBE_BYTES:
                                    continue
                                chunk, verified = head, True
                                self._require_flac(head)
                            h.update(chunk)
                            fh.write(chunk)
                        if not verified:  # whole body shorter than the probe
                            if not head:
                                raise DownloadError("empty", "zero bytes received", transient=True)
                            self._require_flac(head)
                            h.update(head)
                            fh.write(head)
            if expect is not None and n < expect:
                raise DownloadError("truncated", f"got {n} of {expect} bytes", transient=True)
            digest = h.hexdigest()
            dest = self.blobs / digest
            os.replace(tmp, dest)
            return digest, dest, n
        except DownloadError as e:
            e.bytes, e.ms = n, int((time.monotonic() - t0) * 1000)
            raise
        except TimeoutError:  # asyncio.timeout: the whole body took longer than total_timeout
            raise DownloadError("timeout", f"body not complete after {self.total_timeout:g}s ({n} bytes)",
                                transient=True, bytes=n, ms=int((time.monotonic() - t0) * 1000))
        except httpx.TimeoutException as e:
            raise DownloadError("timeout", f"{type(e).__name__}", transient=True, bytes=n,
                                ms=int((time.monotonic() - t0) * 1000))
        except httpx.RemoteProtocolError as e:  # peer closed before the announced length
            raise DownloadError("truncated", f"connection cut after {n} bytes ({e})", transient=True, bytes=n,
                                ms=int((time.monotonic() - t0) * 1000))
        except httpx.TransportError as e:
            raise DownloadError("network", type(e).__name__, transient=True, bytes=n,
                                ms=int((time.monotonic() - t0) * 1000))
        finally:
            tmp.unlink(missing_ok=True)  # after a successful replace this is a no-op

    @staticmethod
    def _require_flac(head: bytes) -> None:
        fmt = flac.sniff(head)
        if fmt != "flac":
            raise DownloadError("not_flac", f"first bytes say {fmt}, not FLAC", transient=False)
        if flac.parse_streaminfo(head) is None:
            raise DownloadError("not_flac", "fLaC magic but no valid STREAMINFO", transient=False)

    async def prefetch_checked(self, track, resolver, *, client: httpx.AsyncClient) -> Path:
        """Resolve (provider chain, magic-checked) and download the full file; return its cache path.

        Raises DownloadError (see fetch_flac) or NoProvider. One retry, with a fresh resolve, on a transient
        failure; never on a wrong-format body."""
        if (hit := self.get(track.key)) is not None:
            return hit
        strict = {"require_flac": True} if getattr(resolver, "verifier", None) is not None else {}
        for attempt in (1, 2):
            res = await resolver.resolve(track.key, **strict)
            host = urlsplit(res.url).netloc
            t0 = time.monotonic()
            try:
                digest, dest, n = await self.fetch_flac(res.url, res.headers, client=client)
            except DownloadError as e:
                e.host = host
                log.warning("download failed key=%s provider=%s host=%s kind=%s bytes=%d ms=%d try=%d: %s", track.key,
                            res.provider or track.provider, host, e.kind, e.bytes, e.ms, attempt, e.detail)
                if e.transient and attempt == 1:
                    await asyncio.sleep(self.retry_delay)
                    continue
                raise
            served_key = res.key or track.key
            if res.provider and track.provider and res.provider != track.provider:
                # another provider served it: storing under the caller's key poisons that key unless ISRC proves identity
                want = getattr(track, "isrc", None)
                got = None
                known = getattr(resolver, "known", lambda _k: None)
                serve_meta = known(res.key) if res.key else None
                caller_meta = known(track.key)
                if serve_meta is not None:
                    got = serve_meta.isrc
                want = want or (caller_meta.isrc if caller_meta is not None else None)
                if not (want and got and want.upper() == got.upper()):
                    log.warning("not caching under %s: served by %s without ISRC match (kept under %s)",
                                track.key, res.provider, served_key)
                    return self._adopt(served_key, digest, dest)
            log.info("provider=%s download key=%s host=%s bytes=%d ms=%d", res.provider or track.provider, track.key,
                     host, n, int((time.monotonic() - t0) * 1000))
            return self._adopt(track.key, digest, dest)
        raise AssertionError("unreachable")

    async def prefetch(self, track, resolver, *, client: httpx.AsyncClient | None = None) -> Path | None:
        """Download the full file for `track` if it is verified FLAC; return its cache path (None on failure)."""
        own = client is None
        http = client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60, connect=10))
        try:
            return await self.prefetch_checked(track, resolver, client=http)
        except DownloadError:
            return None  # already logged with its reason
        finally:
            if own:
                await http.aclose()
