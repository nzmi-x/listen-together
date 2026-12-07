"""Content-addressed file cache with LRU eviction (default ceiling 20 GiB)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx

from . import flac

log = logging.getLogger("origin.cache")
DEFAULT_MAX_BYTES = 20 * 1024**3


def default_root() -> Path:
    return Path.home() / ".cache" / "listen-together"


class Cache:
    """Blobs live at <root>/blobs/<sha256>; index.json maps track key -> digest.

    Recency is the blob's mtime (touched on every get), so LRU survives restarts.
    """

    def __init__(self, root: Path | None = None, max_bytes: int = DEFAULT_MAX_BYTES):
        self.root = Path(root) if root else default_root()
        self.max_bytes = max_bytes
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

    async def prefetch(self, track, resolver, *, client: httpx.AsyncClient | None = None) -> Path | None:
        """Download the full file for `track` if it is verified FLAC; return its cache path."""
        if (hit := self.get(track.key)) is not None:
            return hit
        own = client is None
        http = client or httpx.AsyncClient(follow_redirects=True, timeout=60)
        try:
            # a real Resolver verifies each provider's bytes and falls through; test doubles resolve plainly
            strict = {"require_flac": True} if getattr(resolver, "verifier", None) is not None else {}
            t0 = time.monotonic()
            res = await resolver.resolve(track.key, **strict)
            if not (await flac.verify(res.url, res.headers, client=http)).ok:
                return None
            h = hashlib.sha256()
            tmp = self.blobs / f".{track.key.replace(':', '_')}.part"
            try:
                with tmp.open("wb") as fh:
                    async with http.stream("GET", res.url, headers=res.headers) as r:
                        r.raise_for_status()
                        async for chunk in r.aiter_bytes(256 * 1024):
                            h.update(chunk)
                            fh.write(chunk)
                digest = h.hexdigest()
                dest = self.blobs / digest
                os.replace(tmp, dest)
            except BaseException as e:  # incl. cancellation at shutdown: never leave a partial blob behind
                tmp.unlink(missing_ok=True)
                if isinstance(e, httpx.HTTPError):
                    return None
                raise
            log.info("provider=%s download key=%s bytes=%d ms=%d", res.provider or track.provider, track.key,
                     dest.stat().st_size, (time.monotonic() - t0) * 1000)
            return self._adopt(track.key, digest, dest)
        finally:
            if own:
                await http.aclose()
