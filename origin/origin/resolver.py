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
import re
import time
from collections import OrderedDict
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
    provider: str = ""  # which provider actually serves the bytes (may differ from the key's prefix)
    key: str = ""       # that provider's own key, e.g. "mono:158233189067153408"


class ProviderError(Exception):
    """A provider answered but cannot serve the track (e.g. no stream URL in the reply)."""


class NoProvider(Exception):
    """Every provider failed. `tried` lists what was attempted and why it failed."""

    def __init__(self, key: str, tried: list[dict]):
        super().__init__(f"no provider can serve {key}")
        self.key, self.tried = key, tried

    def body(self) -> dict:
        return {"error": str(self), "tried": self.tried}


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
        url = r.json().get("url")
        if not url:
            raise ProviderError("no url in reply")
        return Resolved(url=url, headers={})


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


def base_title(title: str) -> str:
    """Comparable core of a title: drops (..) / [..] groups and a " - suffix", casefolded, alnum only."""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title.casefold())
    t = t.split(" - ")[0]
    return " ".join(re.sub(r"[^\w]+", " ", t).split())


def fallback_candidates(tracks: list[Track], meta: Track, tol: int = DURATION_TOLERANCE_MS) -> list[Track]:
    """Tracks from another provider that are plausibly the same recording as `meta`.

    Duration must be within `tol` ms. The same ISRC proves identity; otherwise the core title must match
    (the query was title+artist, but search is fuzzy and two different songs can share a length).
    Best first: same ISRC, exact title, smallest duration difference."""
    norm = lambda x: " ".join(x.casefold().split())  # noqa: E731
    out = []
    for t in tracks:
        if abs(t.duration_ms - meta.duration_ms) > tol:
            continue
        same_isrc = bool(meta.isrc and t.isrc and meta.isrc.upper() == t.isrc.upper())
        if not same_isrc and base_title(t.title) != base_title(meta.title):
            continue
        out.append((not same_isrc, norm(t.title) != norm(meta.title), abs(t.duration_ms - meta.duration_ms), t))
    return [t for *_k, t in sorted(out, key=lambda x: x[:3])]


MATCH_DURATION_TOL_MS = 3000
MATCH_MIN_SCORE = 0.7


def _words(x: str) -> set[str]:
    return set(re.sub(r"[^\w]+", " ", x.casefold()).split())


def artist_ok(want: str, got: str) -> bool:
    """Loose artist guard: YouTube says "Daft Punk - Topic" or "DaftPunkVEVO", providers say "Daft Punk"."""
    a, b = _words(want), _words(got)
    if not a or not b:
        return False
    squash = lambda x: re.sub(r"[^\w]", "", x.casefold())  # noqa: E731
    sa, sb = squash(want), squash(got)
    return bool(a & b) or (len(sb) >= 3 and sb in sa) or (len(sa) >= 3 and sa in sb)


def score_match(t: Track, *, title: str, artist: str, duration_ms: int | None, isrc: str | None,
                tol: int = MATCH_DURATION_TOL_MS) -> tuple[str, float] | None:
    """How well `t` is the wanted recording: ("isrc", 1.0), ("title", 0..1) or None when a guard fails.

    Guards: duration within `tol` when known; an equal ISRC proves identity, a different one rules it out;
    otherwise the core title must match and the artist must overlap."""
    diff = abs(t.duration_ms - duration_ms) if duration_ms else None
    if diff is not None and t.duration_ms and diff > tol:
        return None
    if isrc and t.isrc:
        if t.isrc.upper() == isrc.upper():
            return "isrc", 1.0
        return None
    if base_title(t.title) != base_title(title) or not base_title(title):
        return None
    if not artist_ok(artist, t.artist):
        return None
    closeness = 1.0 if diff is None else 1 - diff / tol
    exact = " ".join(t.title.casefold().split()) == " ".join(title.casefold().split())
    return "title", round(0.6 + 0.2 * closeness + (0.2 if exact else 0.1), 3)


RESOLVE_CACHE_TTL_S = 600
META_MAX = 5000
MAX_FALLBACK_TRIES = 3
_FAILS = (httpx.HTTPError, ProviderError, KeyError, ValueError)


def why(e: Exception) -> str:
    """Short, URL-free reason for the `tried` list."""
    if isinstance(e, httpx.HTTPStatusError):
        code = ""
        try:
            code = (e.response.json() or {}).get("code") or ""
        except Exception:
            pass
        return f"HTTP {e.response.status_code}" + (f" {code}" if code else "")
    if isinstance(e, httpx.HTTPError):
        return type(e).__name__
    return str(e) or type(e).__name__


class Resolver:
    """Tries providers in order; first provider with results (or a working stream) wins."""

    def __init__(self, providers: list[Provider], clock=time.monotonic, index=None):
        self.providers = providers
        self.clock = clock
        self.index = index  # optional persistent TrackIndex: key -> metadata, survives restarts
        self.meta: OrderedDict[str, Track] = OrderedDict()   # key -> metadata seen in searches / hints
        self._served: dict[str, tuple[str, str, float]] = {}  # key -> (provider, its id, when) that worked

    def remember(self, *tracks: Track) -> None:
        """Keep metadata so a track that its own provider refuses can be found elsewhere."""
        for t in tracks:
            self.meta[t.key] = t
            self.meta.move_to_end(t.key)
        while len(self.meta) > META_MAX:
            self.meta.popitem(last=False)
        if self.index is not None:
            self.index.put(*tracks)

    def known(self, key: str) -> Track | None:
        return self.meta.get(key) or (self.index.get(key) if self.index is not None else None)

    async def match(self, *, title: str, artist: str, duration_ms: int | None = None,
                    isrc: str | None = None) -> list[tuple[Track, str, float]]:
        """Candidates for a recording known only by metadata, best first: (track, "isrc"|"title", score).

        Providers are searched in order (ISRC first when given); ISRC matches outrank title matches."""
        out: list[tuple[Track, str, float]] = []
        seen: set[str] = set()
        queries = ([isrc] if isrc else []) + ([f"{artist} {title}".strip()] if title else [])
        for p in self.providers:
            for q in queries:
                try:
                    found = await p.search(q)
                except _FAILS as e:
                    log.warning("match search on %s failed: %s", p.name, why(e))
                    continue
                self.remember(*found)
                for t in found:
                    sc = score_match(t, title=title, artist=artist, duration_ms=duration_ms, isrc=isrc)
                    if sc and t.key not in seen and sc[1] >= MATCH_MIN_SCORE:
                        seen.add(t.key)
                        out.append((t, sc[0], sc[1]))
            if out:
                break  # the primary provider had something plausible; do not mix in lower quality
        return sorted(out, key=lambda x: (-x[2], abs(x[0].duration_ms - (duration_ms or x[0].duration_ms))))

    @classmethod
    def default(cls, client: httpx.AsyncClient, index=None) -> "Resolver":
        return cls([ArcodProvider(client), MonochromeProvider(client)], index=index)

    async def search(self, q: str) -> list[Track]:
        for p in self.providers:
            try:
                tracks = await p.search(q)
            except (httpx.HTTPError, ValueError, KeyError) as e:
                log.warning("provider %s search failed: %s", p.name, e)
                continue
            if tracks:
                self.remember(*tracks)
                return tracks
        return []

    async def search_primary(self, q: str) -> list[Track]:
        """Search only the primary (Qobuz/Arcod) provider; errors yield []."""
        try:
            tracks = await self.providers[0].search(q)
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.warning("primary search failed: %s", e)
            return []
        self.remember(*tracks)
        return tracks

    def _provider(self, name: str):
        return next((p for p in self.providers if p.name == name), None)

    async def _serve(self, key: str, p, id: str, since: float | None = None) -> Resolved:
        r = await p.resolve(id)
        # `since`: a cache hit keeps its original timestamp, so the TTL counts from when the choice was
        # made (and a recovered primary is re-checked on schedule), not from the last time it was used.
        self._served[key] = (p.name, id, self.clock() if since is None else since)
        return Resolved(url=r.url, headers=r.headers, provider=p.name, key=f"{p.name}:{id}")

    async def _search_other(self, p, meta: Track) -> list[Track]:
        found: list[Track] = []
        for q in ([meta.isrc] if meta.isrc else []) + [f"{meta.artist} {meta.title}".strip()]:
            try:
                found = fallback_candidates(await p.search(q), meta)
            except _FAILS as e:
                log.warning("fallback search on %s failed: %s", p.name, why(e))
                continue
            if found:
                break
        return found

    async def resolve(self, key: str, hint: Track | None = None) -> Resolved:
        """Resolve `key`; if its provider cannot serve it, find the same recording on the other providers.

        `hint` (or an earlier search) supplies the title/artist/duration that fallback needs. The successful
        provider is remembered per key for RESOLVE_CACHE_TTL_S, so a dead provider is not retried each time.
        The key the caller uses never changes; `Resolved.provider` says who actually serves it."""
        if hint is not None:
            self.remember(hint)
        tried: list[dict] = []
        attempted: set[str] = set()
        prefix, _, id = key.partition(":")

        if (c := self._served.get(key)) and self.clock() - c[2] < RESOLVE_CACHE_TTL_S and (p := self._provider(c[0])):
            attempted.add(p.name)
            try:
                return await self._serve(key, p, c[1], since=c[2])
            except _FAILS as e:
                self._served.pop(key, None)
                tried.append({"provider": p.name, "error": why(e)})

        named = self._provider(prefix)
        if named is None:
            tried.append({"provider": prefix, "error": "unknown provider"})
        elif named.name not in attempted:
            attempted.add(named.name)
            try:
                return await self._serve(key, named, id)
            except _FAILS as e:
                tried.append({"provider": named.name, "error": why(e)})
                log.info("%s cannot serve %s (%s); trying other providers", named.name, key, why(e))

        meta = self.known(key)
        if meta is None:
            tried.append({"provider": "*", "error": "no title/artist/duration known for fallback search"})
            raise NoProvider(key, tried)
        for p in self.providers:
            if p.name in attempted:
                continue
            candidates = await self._search_other(p, meta)
            if not candidates:
                tried.append({"provider": p.name, "error": f"no match for {meta.artist} - {meta.title} within 2000 ms"})
                continue
            for t in candidates[:MAX_FALLBACK_TRIES]:
                try:
                    return await self._serve(key, p, t.id)
                except _FAILS as e:
                    tried.append({"provider": p.name, "error": why(e)})
        raise NoProvider(key, tried)
