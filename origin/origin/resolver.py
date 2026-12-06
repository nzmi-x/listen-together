"""Provider chain: Arcod/Qobuz (hi-res primary) then Monochrome (CD fallback).

Arcod endpoints used (found by probing https://arcod.xyz, unauthenticated guest):
  search : GET /api/search?q=&limit=20  -> data.tracks.items[] (data.albums.items is album-level only)
  stream : GET /api/player/stream/<qobuz track id>?quality=27
           -> {"url": "https://api.arcod.xyz/v2/stream/play?t=...", "mimeType": "audio/flac", ...}
           quality 27 = Qobuz max (up to 24/192). The URL is signed, serves Range, needs no headers.
  (/api/download-music is disabled (410); /api/tidal/* needs config; /api/get-track returns metadata only.)
Monochrome:
  search : GET /search?q=&limit=20 -> {tracks:[{id,title,artistNames[],duration(ms),isrc,artwork}]}
  stream : https://tracks.monochrome.st/track/<id> (16/44.1 FLAC, served as application/octet-stream)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

import httpx

log = logging.getLogger("origin.resolver")

ARCOD = "https://arcod.xyz"
MONOCHROME = "https://tracks.monochrome.st"
ARCOD_QUALITY = "27"


@dataclass(frozen=True)
class Track:
    key: str  # "<provider>:<id>", stable
    provider: str
    id: str
    title: str
    artist: str
    album: str
    duration_ms: int
    isrc: str | None = None
    cover: str | None = None

    def to_json(self) -> dict:
        return {"key": self.key, "provider": self.provider, "id": self.id, "title": self.title,
                "artist": self.artist, "album": self.album, "durationMs": self.duration_ms,
                "isrc": self.isrc, "cover": self.cover}


@dataclass(frozen=True)
class Resolved:
    url: str
    headers: dict[str, str] = field(default_factory=dict)


class Provider(Protocol):
    name: str

    async def search(self, q: str) -> list[Track]: ...
    async def resolve(self, id: str) -> Resolved: ...


class ArcodProvider:
    name = "qobuz"

    def __init__(self, client: httpx.AsyncClient, base: str = ARCOD):
        self.http, self.base = client, base

    async def search(self, q: str) -> list[Track]:
        r = await self.http.get(f"{self.base}/api/search", params={"q": q, "limit": 20})
        r.raise_for_status()
        items = ((r.json().get("data") or {}).get("tracks") or {}).get("items") or []
        out = []
        for t in items:
            if not t.get("streamable", True):
                continue
            album = t.get("album") or {}
            title = t["title"] + (f" ({t['version']})" if t.get("version") else "")
            out.append(Track(
                key=f"qobuz:{t['id']}", provider=self.name, id=str(t["id"]), title=title,
                artist=(t.get("performer") or {}).get("name", ""), album=album.get("title", ""),
                duration_ms=int(t.get("duration") or 0) * 1000, isrc=t.get("isrc"),
                cover=(album.get("image") or {}).get("large")))
        return out

    async def resolve(self, id: str) -> Resolved:
        r = await self.http.get(f"{self.base}/api/player/stream/{id}", params={"quality": ARCOD_QUALITY})
        r.raise_for_status()
        return Resolved(url=r.json()["url"], headers={})


class MonochromeProvider:
    name = "mono"

    def __init__(self, client: httpx.AsyncClient, base: str = MONOCHROME):
        self.http, self.base = client, base

    async def search(self, q: str) -> list[Track]:
        r = await self.http.get(f"{self.base}/search", params={"q": q, "limit": 20})
        r.raise_for_status()
        out = []
        for t in r.json().get("tracks", []):
            if t.get("playable") is False:
                continue
            artist = t.get("artist") or ", ".join(t.get("artistNames") or [])
            out.append(Track(
                key=f"mono:{t['id']}", provider=self.name, id=str(t["id"]), title=t["title"], artist=artist,
                album=t.get("album") or "", duration_ms=int(t.get("duration") or 0), isrc=t.get("isrc"),
                cover=t.get("artwork")))
        return out

    async def resolve(self, id: str) -> Resolved:
        return Resolved(url=f"{self.base}/track/{id}", headers={})


DURATION_TOLERANCE_MS = 2000


def match_candidates(tracks: list[Track], *, duration_ms: int, title: str = "", isrc: str | None = None,
                     tol: int = DURATION_TOLERANCE_MS) -> list[Track]:
    """Keep only tracks within `tol` ms of `duration_ms` (and, if both sides know an ISRC, equal ISRC).

    Ordered: exact (case-insensitive) title first, then smallest duration difference."""
    norm = lambda x: " ".join(x.casefold().split())  # noqa: E731
    keep = []
    for t in tracks:
        if abs(t.duration_ms - duration_ms) > tol:
            continue
        if isrc and t.isrc and t.isrc.upper() != isrc.upper():
            continue
        keep.append(t)
    return sorted(keep, key=lambda t: (norm(t.title) != norm(title) if title else False,
                                       abs(t.duration_ms - duration_ms)))


async def find_candidates(resolver, *, isrc: str | None, title: str, artist: str,
                          duration_ms: int) -> list[tuple[str, list[Track]]]:
    """Candidate groups in resolution order: (a) ISRC, (b) title+artist; both duration-gated.

    `resolver` only needs `search_primary(q)`."""
    groups = []
    if isrc:
        c = match_candidates(await resolver.search_primary(isrc), duration_ms=duration_ms, title=title, isrc=isrc)
        if c:
            groups.append(("isrc", c))
    if title and artist:
        c = match_candidates(await resolver.search_primary(f"{artist} {title}"), duration_ms=duration_ms,
                             title=title, isrc=isrc)
        if c:
            groups.append(("title", c))
    return groups


class Resolver:
    """Tries providers in order; first provider with results (or a working stream) wins."""

    def __init__(self, providers: list[Provider]):
        self.providers = providers

    @classmethod
    def default(cls, client: httpx.AsyncClient) -> "Resolver":
        return cls([ArcodProvider(client), MonochromeProvider(client)])

    async def search(self, q: str) -> list[Track]:
        for p in self.providers:
            try:
                tracks = await p.search(q)
            except (httpx.HTTPError, ValueError, KeyError) as e:
                log.warning("provider %s search failed: %s", p.name, e)
                continue
            if tracks:
                return tracks
        return []

    async def search_primary(self, q: str) -> list[Track]:
        """Search only the primary (Qobuz/Arcod) provider; errors yield []."""
        try:
            return await self.providers[0].search(q)
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.warning("primary search failed: %s", e)
            return []

    async def resolve(self, key: str) -> Resolved:
        prefix, _, id = key.partition(":")
        for p in self.providers:
            if p.name == prefix:
                return await p.resolve(id)
        raise KeyError(f"unknown provider in key {key!r}")
