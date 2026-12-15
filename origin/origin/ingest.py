"""Ingest / upgrade logic: turn a track into the best lossless copy we can get, and keep it.

Resolution order for a track: (a) ISRC search on the primary (Qobuz/Arcod) provider,
(b) title+artist search, (c) the caller's sourceUrl. (a) and (b) only accept candidates whose
duration is within 2000 ms. A candidate is only stored as lossless after `flac.verify`.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, Field

from . import flac
from .cache import Cache
from .library import Library
from .resolver import NoProvider, Resolved, Resolver, Track, find_candidates, score_match

MAX_VERIFY = 3  # candidates verified per group
LOSSY_FORMATS = {"mp4", "mp3", "ogg"}  # known lossy containers: worth keeping if nothing lossless exists


class IngestRequest(BaseModel):
    key: str | None = None
    sourceUrl: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    title: str
    artist: str
    album: str = ""
    durationMs: int = Field(ge=0)
    isrc: str | None = None


def q_of(info: flac.StreamInfo | None) -> dict | None:
    return {"bitDepth": info.bit_depth, "sampleRate": info.sample_rate} if info else None


def is_better(new: dict | None, old: dict | None) -> bool:
    """Strict improvement: lossy -> any FLAC, or >= on both depth and rate and > on one. Never a trade."""
    if new is None:
        return False
    if old is None:
        return True
    return (new["bitDepth"] >= old["bitDepth"] and new["sampleRate"] >= old["sampleRate"]
            and new != old)


@dataclass
class Found:
    track: Track
    resolved: Resolved
    info: flac.StreamInfo | None  # None: lossy
    label: str


class Ingestor:
    def __init__(self, resolver: Resolver, cache: Cache, library: Library, client: httpx.AsyncClient):
        self.resolver, self.cache, self.library, self.http = resolver, cache, library, client
        self.busy: set[str] = set()

    async def _find(self, meta: dict) -> tuple[Found | None, Found | None]:
        """(best FLAC, first lossy-but-reachable copy). Each candidate goes through the resolver's provider
        fallback, so a Qobuz track the rights holder blocks can still be served from another provider."""
        groups = await find_candidates(
            self.resolver, isrc=meta.get("isrc"), title=meta["title"], artist=meta["artist"],
            duration_ms=meta["durationMs"])
        lossy: Found | None = None
        for label, tracks in groups:
            best: Found | None = None
            for t in tracks[:MAX_VERIFY]:
                if score_match(t, title=meta["title"], artist=meta["artist"], duration_ms=meta["durationMs"],
                               isrc=meta.get("isrc")) is None:
                    continue  # same wrong-song guard as /match: artist/core-title/duration must fit before verifying bytes
                try:
                    r = await self.resolver.resolve(t.key, hint=t)
                except (KeyError, httpx.HTTPError, ValueError, NoProvider):
                    continue
                via = f"{label}:{t.key}" + (f"@{r.provider}" if r.provider and r.provider != t.provider else "")
                v = await flac.verify(r.url, r.headers, client=self.http)
                if not v.ok:
                    if lossy is None and v.format in LOSSY_FORMATS:
                        lossy = Found(t, r, None, via)
                    continue
                if best is None or (v.info.bit_depth, v.info.sample_rate) > (best.info.bit_depth, best.info.sample_rate):
                    best = Found(t, r, v.info, via)
            if best:
                return best, lossy
        return None, lossy

    async def _best_flac(self, meta: dict) -> Found | None:
        return (await self._find(meta))[0]

    async def _store(self, key: str, url: str, headers: dict, *, info: flac.StreamInfo | None,
                     source: str, meta: dict) -> dict:
        digest, _ = await self.cache.download(url, headers, client=self.http)
        entry = {"digest": digest, "quality": q_of(info), "source": source, "at": int(time.time()),
                 "lossy": info is None, "meta": meta}
        self.library.put(key, entry)  # protects the blob before trim runs
        self.cache.trim()
        return entry

    async def ingest(self, req: IngestRequest) -> tuple[int, dict]:
        meta = {"isrc": req.isrc, "title": req.title, "artist": req.artist, "album": req.album,
                "durationMs": req.durationMs}
        if req.key and ":" in req.key:  # remember what this key is, so provider fallback works for it later
            prov, _, tid = req.key.partition(":")
            self.resolver.remember(Track(key=req.key, provider=prov, id=tid, title=req.title, artist=req.artist,
                                         album=req.album, duration_ms=req.durationMs, isrc=req.isrc))
        if req.key and (e := self.library.get(req.key)) and not e["lossy"]:
            return 200, {"status": "exists", "quality": e["quality"], "key": req.key}
        lock = req.key or f"{req.artist}|{req.title}"
        if lock in self.busy:
            return 409, {"status": "busy", "key": req.key}
        self.busy.add(lock)
        try:
            found, lossy = await self._find(meta)
            try:
                if found:
                    key = req.key or found.track.key
                    if req.key is None and (e := self.library.get(key)) and not e["lossy"]:
                        return 200, {"status": "exists", "quality": e["quality"], "key": key}
                    e = await self._store(key, found.resolved.url, found.resolved.headers, info=found.info,
                                          source=found.label, meta=meta)
                    return 200, {"status": "ingested", "quality": e["quality"], "key": key}
                if req.sourceUrl:
                    key = req.key or "src:" + hashlib.sha1(req.sourceUrl.encode()).hexdigest()[:16]
                    v = await flac.verify(req.sourceUrl, req.headers, client=self.http)
                    e = await self._store(key, req.sourceUrl, req.headers, info=v.info if v.ok else None,
                                          source="sourceUrl", meta=meta)
                    return 200, {"status": "ingested" if v.ok else "lossy", "quality": e["quality"], "key": key}
                if lossy:  # nothing lossless anywhere: keep the best lossy copy, flagged so it can be upgraded
                    key = req.key or lossy.track.key
                    if (e := self.library.get(key)) and e["lossy"]:
                        return 200, {"status": "lossy", "quality": None, "key": key}
                    e = await self._store(key, lossy.resolved.url, lossy.resolved.headers, info=None,
                                          source=lossy.label, meta=meta)
                    return 200, {"status": "lossy", "quality": None, "key": key}
            except httpx.HTTPError as ex:
                return 502, {"status": "failed", "error": str(ex) or type(ex).__name__}
            return 404, {"status": "not_found"}
        finally:
            self.busy.discard(lock)

    async def upgrade(self, key: str) -> tuple[int, dict]:
        entry = self.library.get(key)
        if entry is None:
            return 404, {"error": "not in library"}
        if key in self.busy:
            return 409, {"status": "busy"}
        self.busy.add(key)
        try:
            old = entry["quality"] if not entry["lossy"] else None
            found = await self._best_flac(entry["meta"])
            new = q_of(found.info) if found else None
            if not (found and is_better(new, old)):  # never downgrade, never trade sideways
                return 200, {"upgraded": False, "from": old, "to": new}
            try:
                await self._store(key, found.resolved.url, found.resolved.headers, info=found.info,
                                  source=found.label, meta=entry["meta"])
            except httpx.HTTPError as ex:
                return 502, {"upgraded": False, "from": old, "error": str(ex) or type(ex).__name__}
            return 200, {"upgraded": True, "from": old, "to": new}
        finally:
            self.busy.discard(key)
