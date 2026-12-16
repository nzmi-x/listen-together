"""Provider chain: Arcod/Qobuz (hi-res primary), Monochrome (CD fallback), NetEase via gdstudio (last lossless).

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

import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Protocol

import httpx

from .flac import quality_fields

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
    duration_ms: int | None  # None / 0 = unknown (e.g. NetEase via gdstudio returns no duration)
    isrc: str | None = None
    cover: str | None = None
    bit_depth: int = 0      # best quality the provider advertises for this row; 0 = unknown
    sample_rate: int = 0
    also: tuple[str, ...] = ()  # keys of the same song on other providers (aggregate search only)

    def to_json(self) -> dict:
        # `id` is the composite key too: a bare provider id is ambiguous (two providers can own the same number)
        # and a client that streams by `id` must never be handed one.
        return {"key": self.key, "provider": self.provider, "id": self.key, "title": self.title,
                "artist": self.artist, "album": self.album, "durationMs": self.duration_ms or None,
                "isrc": self.isrc, "cover": self.cover, "bitDepth": self.bit_depth or None,
                "sampleRate": self.sample_rate or None, "sources": [self.key, *self.also],
                **quality_fields(self.bit_depth, self.sample_rate)}


@dataclass(frozen=True)
class Resolved:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    provider: str = ""  # which provider actually serves the bytes (may differ from the key's prefix)
    key: str = ""       # that provider's own key, e.g. "mono:158233189067153408"


class ProviderError(Exception):
    """A provider answered but cannot serve the track (e.g. no stream URL in the reply)."""


class NotLossless(ProviderError):
    """The provider's bytes are not FLAC whatever it claims (e.g. an mp4 labelled flac)."""

    def __init__(self, detected: str):
        super().__init__(f"not lossless ({detected})")
        self.detected = detected


class NoProvider(Exception):
    """Every provider failed. `tried` lists what was attempted and why it failed."""

    def __init__(self, key: str, tried: list[dict]):
        super().__init__(f"no provider can serve {key}")
        self.key, self.tried = key, tried

    def body(self) -> dict:
        return {"error": str(self), "tried": self.tried}


class CircuitOpen(ProviderError):
    """The provider answered 429 / refused connections a moment ago: skipped without a request."""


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
            try:
                bits = int(t.get("maximum_bit_depth") or 0)
                rate = int(float(t.get("maximum_sampling_rate") or 0) * 1000)
            except (TypeError, ValueError):
                bits = rate = 0
            out.append(Track(
                key=f"qobuz:{t['id']}", provider=self.name, id=str(t["id"]), title=title,
                artist=(t.get("performer") or {}).get("name", ""), album=album.get("title", ""),
                duration_ms=int(t.get("duration") or 0) * 1000, isrc=t.get("isrc"),
                cover=(album.get("image") or {}).get("large"), bit_depth=bits, sample_rate=rate))
        return out

    async def resolve(self, id: str) -> Resolved:
        r = await self.http.get(f"{self.base}/api/player/stream/{id}", params={"quality": ARCOD_QUALITY})
        r.raise_for_status()
        url = r.json().get("url")
        if not url:
            raise ProviderError("no url in reply")
        return Resolved(url=url, headers={})


class MonochromeProvider:
    """Talks to the Monochrome HiFi API directly (no add-on in between). Keys are "mono:<id>"."""

    def __init__(self, client: httpx.AsyncClient, base: str = MONOCHROME, name: str = "mono", session: str = ""):
        self.http, self.base, self.name = client, base, name
        # Monochrome gatekeeps /track/ behind a playback session (?s=…, a few hours per Turnstile
        # solve; see MONO_SESSION). Without it every resolve 401s and mono matching is search-only.
        self._session = session or os.environ.get("MONO_SESSION", "")

    async def search(self, q: str) -> list[Track]:
        r = await self.http.get(f"{self.base}/search", params={"q": q, "limit": 20})
        r.raise_for_status()
        out = []
        for t in r.json().get("tracks", []):
            if t.get("playable") is False:
                continue
            artist = t.get("artist") or ", ".join(t.get("artistNames") or [])
            out.append(Track(
                key=f"{self.name}:{t['id']}", provider=self.name, id=str(t["id"]), title=t["title"], artist=artist,
                album=t.get("album") or "", duration_ms=int(t.get("duration") or 0), isrc=t.get("isrc"),
                cover=t.get("artwork")))
        return out

    async def resolve(self, id: str) -> Resolved:
        url = f"{self.base}/track/{id}"
        if self._session:
            url += f"?s={self._session}"
        return Resolved(url=url, headers={})


MONO_ADDON = "https://bitchord-monochrome-addon.onrender.com"
_QUALITY = {"HI_RES_LOSSLESS": (24, 96000), "HI_RES": (24, 96000), "LOSSLESS": (16, 44100)}


class MonochromeAddonProvider:
    """The Monochrome add-on (a Stremio/BitChord-style add-on): GET /search?q= and GET /stream/<id>.

      search : {tracks:[{id,title,artist,duration(seconds),isrc,artworkURL,audioQuality}]}
      stream : {url, format, sampleRate, bitDepth, headers}   (headers must be sent with the audio request)
    Same ids as the Monochrome API, so keys stay "mono:<id>". The first call can be slow (free-tier cold start)."""

    def __init__(self, client: httpx.AsyncClient, base: str = MONO_ADDON, name: str = "mono"):
        self.http, self.base, self.name = client, base.rstrip("/"), name

    async def search(self, q: str) -> list[Track]:
        r = await self.http.get(f"{self.base}/search", params={"q": q})
        r.raise_for_status()
        out = []
        for t in r.json().get("tracks", []):
            if t.get("format") not in (None, "flac"):
                continue
            bits, rate = _QUALITY.get(str(t.get("audioQuality") or ""), (0, 0))
            out.append(Track(
                key=f"{self.name}:{t['id']}", provider=self.name, id=str(t["id"]), title=t["title"],
                artist=t.get("artist") or "", album=t.get("album") or "",
                duration_ms=int(round(float(t.get("duration") or 0) * 1000)), isrc=t.get("isrc"),
                cover=t.get("artworkURL"), bit_depth=bits, sample_rate=rate))
        return out

    async def resolve(self, id: str) -> Resolved:
        r = await self.http.get(f"{self.base}/stream/{id}")
        r.raise_for_status()
        j = r.json()
        if not j.get("url"):
            raise ProviderError("no url in reply")
        return Resolved(url=j["url"], headers={str(k): str(v) for k, v in (j.get("headers") or {}).items()})


GDSTUDIO = "https://music-api.gdstudio.xyz/api.php"
NETEASE_TIMEOUT_S = 15.0
NETEASE_MIN_KBPS = 700   # anything below this is a lossy rendition, whatever the URL says
NETEASE_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")


class NeatProvider:
    """NetEase Cloud Music through the public gdstudio aggregator API. No account, no token. Keys: "netease:<id>".

      search : GET ?types=search&source=netease&name=<q>&count=20
               -> [{id, name, artist[], album, pic_id, url_id, lyric_id, source}]   (no duration, no ISRC)
      resolve: GET ?types=url&source=netease&id=<id>&br=999000 -> {url, br(kbps), size}
    Rows have unknown duration. Whether the bytes are really FLAC is only proven by the caller's byte
    verification (require_flac), never by `br` or the URL extension."""

    name = "netease"

    def __init__(self, client: httpx.AsyncClient, base: str = GDSTUDIO, timeout: float = NETEASE_TIMEOUT_S):
        self.http, self.base = client, base
        self.search_timeout = self.resolve_timeout = timeout  # the Resolver bounds search by this, not its 4 s default

    async def _get(self, params: dict):
        try:
            async with asyncio.timeout(self.resolve_timeout):
                r = await self.http.get(self.base, params=params, timeout=self.resolve_timeout)
                r.raise_for_status()
                return r.json()
        except TimeoutError:
            raise ProviderError(f"timeout after {self.resolve_timeout:g}s") from None

    async def search(self, q: str) -> list[Track]:
        rows = await self._get({"types": "search", "source": "netease", "name": q, "count": 20})
        if not isinstance(rows, list):
            return []
        out = []
        for t in rows:
            if not isinstance(t, dict) or not t.get("id") or not t.get("name"):
                continue
            artist = t.get("artist") or []
            out.append(Track(
                key=f"{self.name}:{t['id']}", provider=self.name, id=str(t["id"]), title=str(t["name"]),
                artist=artist if isinstance(artist, str) else ", ".join(map(str, artist)),
                album=str(t.get("album") or ""), duration_ms=None, cover=None))  # pic needs a second API call
        return out

    async def resolve(self, id: str) -> Resolved:
        j = await self._get({"types": "url", "source": "netease", "id": id, "br": 999000})
        j = j if isinstance(j, dict) else {}
        url = j.get("url")
        if not url or not str(url).startswith(("http://", "https://")):
            raise ProviderError("no url in reply")
        try:
            br = int(float(j.get("br") or 0))
        except (TypeError, ValueError):
            br = 0
        if br < NETEASE_MIN_KBPS:
            raise ProviderError(f"not lossless (br {br})")
        return Resolved(url=str(url), headers={"User-Agent": NETEASE_UA})


# name used in LISTEN_PROVIDERS -> factory(client). Order in the env var IS the priority.
PROVIDER_FACTORIES = {
    "qobuz": lambda c: ArcodProvider(c),
    "monochrome": lambda c: MonochromeAddonProvider(c, os.environ.get("LISTEN_MONO_ADDON") or MONO_ADDON),
    "monochrome-direct": lambda c: MonochromeProvider(c),   # alternative to "monochrome"; same "mono:" keys
    "netease": lambda c: NeatProvider(c, os.environ.get("LISTEN_GDSTUDIO") or GDSTUDIO),
}
# Temporary, health-driven order: qobuz (Arcod) and monochrome are currently dead, so the working lossless
# source goes first. Restore "qobuz,monochrome,netease" once they recover. LISTEN_PROVIDERS overrides it.
DEFAULT_PROVIDERS = "netease,qobuz,monochrome"


def build_providers(client: httpx.AsyncClient, spec: str | None = None) -> list:
    """Providers named in `spec` (default env LISTEN_PROVIDERS, else DEFAULT_PROVIDERS), in priority order.

    Unknown names are logged and skipped; two providers never share a key prefix."""
    spec = spec if spec is not None else os.environ.get("LISTEN_PROVIDERS", DEFAULT_PROVIDERS)
    out: list = []
    for name in (n.strip().lower() for n in spec.split(",")):
        if not name:
            continue
        factory = PROVIDER_FACTORIES.get(name)
        if factory is None:
            log.warning("LISTEN_PROVIDERS: unknown provider %r ignored", name)
            continue
        p = factory(client)
        if any(q.name == p.name for q in out):
            log.warning("LISTEN_PROVIDERS: %r duplicates key prefix %r, ignored", name, p.name)
            continue
        out.append(p)
    return out


DURATION_TOLERANCE_MS = 2000


def dur_diff(a: int | None, b: int | None) -> int | None:
    """|a - b| in ms, or None when either side is unknown (None or 0)."""
    return abs(a - b) if a and b else None


def match_candidates(tracks: list[Track], *, duration_ms: int, title: str = "", isrc: str | None = None,
                     tol: int = DURATION_TOLERANCE_MS) -> list[Track]:
    """Keep only tracks within `tol` ms of `duration_ms` (and, if both sides know an ISRC, equal ISRC).

    Ordered: exact (case-insensitive) title first, then smallest duration difference."""
    norm = lambda x: " ".join(x.casefold().split())  # noqa: E731
    keep = []
    for t in tracks:
        d = dur_diff(t.duration_ms, duration_ms)
        if d is not None and d > tol:   # unknown duration (None/0) passes; a known one is held to `tol`
            continue
        if isrc and t.isrc and t.isrc.upper() != isrc.upper():
            continue
        keep.append(t)
    return sorted(keep, key=lambda t: (norm(t.title) != norm(title) if title else False,
                                       _unknown_last(dur_diff(t.duration_ms, duration_ms))))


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


def _unknown_last(d: int | None) -> int:
    return d if d is not None else 10**9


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
        d = dur_diff(t.duration_ms, meta.duration_ms)
        if d is not None and d > tol:
            continue
        same_isrc = bool(meta.isrc and t.isrc and meta.isrc.upper() == t.isrc.upper())
        if not same_isrc:
            if meta.artist:
                if not artist_ok(meta.artist, t.artist) or base_title(t.title) != base_title(meta.title):
                    continue
            else:  # no artist to check: an unknown-duration variant (live/remix/...) must not pass on core title alone
                if not t.duration_ms or norm(t.title) != norm(meta.title):
                    continue
        out.append((not same_isrc, norm(t.title) != norm(meta.title), _unknown_last(d), t))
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
    diff = dur_diff(t.duration_ms, duration_ms)   # None when either side is unknown
    if diff is not None and diff > tol:
        return None
    if isrc and t.isrc:
        if t.isrc.upper() == isrc.upper():
            return "isrc", 1.0
        return None
    if base_title(t.title) != base_title(title) or not base_title(title):
        return None
    if not artist_ok(artist, t.artist):
        return None
    if not t.duration_ms and " ".join(t.title.casefold().split()) != " ".join(title.casefold().split()):
        return None  # unknown candidate duration: a live/remix/acoustic variant must not score on core title alone
    # unknown row duration (provider gives none) is unproven, so it ranks below a close known one
    closeness = (1 - diff / tol) if diff is not None else (0.5 if duration_ms and not t.duration_ms else 1.0)
    exact = " ".join(t.title.casefold().split()) == " ".join(title.casefold().split())
    return "title", round(0.6 + 0.2 * closeness + (0.2 if exact else 0.1), 3)


def primary_artist(a: str) -> str:
    """"Daft Punk, Pharrell Williams" / "A feat. B" / "A & B" -> "daftpunk" (squashed lead artist)."""
    lead = re.split(r",|&|;|\bfeat\b\.?|\bft\b\.?|\bx\b|\bwith\b", a.casefold())[0]
    return re.sub(r"[^\w]", "", lead)


def same_song(a: Track, b: Track, tol: int = DURATION_TOLERANCE_MS) -> bool:
    """Same recording on two providers: durations within `tol`, equal core title, same lead artist (or same ISRC)."""
    if a.duration_ms and b.duration_ms and abs(a.duration_ms - b.duration_ms) > tol:
        return False
    if a.isrc and b.isrc and a.isrc.upper() == b.isrc.upper():
        return True
    ta, tb = base_title(a.title), base_title(b.title)
    pa, pb = primary_artist(a.artist), primary_artist(b.artist)
    return bool(ta) and ta == tb and bool(pa) and (pa == pb or pa in pb or pb in pa)


def merge_rows(per_provider: list[list[Track]]) -> list[Track]:
    """Merge rows of the same song across providers (given in priority order).

    The winner is the copy with the best advertised quality (bit depth, then rate); ties go to the earlier,
    higher-priority provider. The others' keys are kept in `also`. Group order follows first appearance."""
    groups: list[list[Track]] = []
    for rows in per_provider:
        for t in rows:
            for g in groups:
                if same_song(g[0], t):
                    g.append(t)
                    break
            else:
                groups.append([t])
    out = []
    for g in groups:
        best = g[0]
        for t in g[1:]:
            if (t.bit_depth, t.sample_rate) > (best.bit_depth, best.sample_rate):
                best = t
        out.append(replace(best, also=tuple(t.key for t in g if t.key != best.key)))
    return out


SEARCH_TIMEOUT_S = 4.0
SEARCH_CACHE_TTL_S = 60
SEARCH_CACHE_MAX = 256
VERIFY_MEMO_TTL_S = 600
VERIFY_MEMO_MAX = 1024

BREAKER_TTL_S = 60       # a provider that answered 429 / refused the connection is skipped this long
RETRY_429_S = 1.2        # one retry after this pause before the breaker opens
RESOLVE_CACHE_TTL_S = 600
META_MAX = 5000
MAX_FALLBACK_TRIES = 3
_FAILS = (httpx.HTTPError, ProviderError, KeyError, ValueError)
_CONNECT_FAILS = (httpx.ConnectError, httpx.ConnectTimeout)
_BREAKER_FAILS = _CONNECT_FAILS + (httpx.ReadTimeout, httpx.PoolTimeout)  # read/pool timeouts open the breaker too


def _rate_limited(e: Exception) -> bool:
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429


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


def note(provider: str, e: Exception) -> dict:
    """A `tried` entry; a non-FLAC stream also says what it really was."""
    d = {"provider": provider, "error": why(e)}
    if isinstance(e, NotLossless):
        d["detected"] = e.detected
    return d


class Resolver:
    """Tries providers in order; first provider with results (or a working stream) wins."""

    def __init__(self, providers: list[Provider], clock=time.monotonic, index=None,
                 search_timeout: float = SEARCH_TIMEOUT_S, lossy=None, sleep=asyncio.sleep,
                 breaker_ttl: float = BREAKER_TTL_S):
        self.providers = providers  # priority order: first is tried first and wins quality ties
        # Last-resort LOSSY source (e.g. ytdlp.YtDlpProvider): never searched, never part of the lossless chain,
        # only reached by resolve(..., allow_lossy=True) after every lossless provider failed for the key.
        self.lossy = lossy
        self.clock = clock
        self.sleep = sleep
        self.search_timeout = search_timeout
        self.breaker_ttl = breaker_ttl
        self._open: dict[str, tuple[float, str]] = {}   # provider -> (opened at, reason); in-memory circuit breaker
        self._failing: set[str] = set()                 # providers whose last resolve failed (any reason)
        self._healthy: set[str] = set()                 # providers that have served successfully this process
        # async (url, headers) -> flac.Verdict; set by the app. Needed for require_flac.
        self.verifier = None
        self._verdicts: OrderedDict[str, object] = OrderedDict()
        self._searches: OrderedDict[str, tuple[float, list[Track]]] = OrderedDict()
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

    def owners(self, bare: str) -> list[str]:
        """Every known key "<provider>:<bare>" (from searches this process saw and the persistent index)."""
        found = {k for k in self.meta if k.partition(":")[2] == bare}
        if self.index is not None:
            found.update(self.index.owners(bare))
        return sorted(found)

    def known(self, key: str) -> Track | None:
        return self.meta.get(key) or (self.index.get(key) if self.index is not None else None)

    # ---- circuit breaker ----------------------------------------------------------------------------------------

    def circuit_open(self, name: str) -> str | None:
        """Why `name` is being skipped ("HTTP 429", "ConnectError"), or None when it may be called."""
        hit = self._open.get(name)
        if hit is None:
            return None
        if self.clock() - hit[0] >= self.breaker_ttl:
            del self._open[name]
            return None
        return hit[1]

    def open_providers(self) -> dict[str, str]:
        return {p.name: r for p in self.providers if (r := self.circuit_open(p.name))}

    def healthy(self, name: str) -> bool:
        """True when `name` has served a successful resolve in this process (used to distrust cold cached rows)."""
        return name in self._healthy

    def suspect(self, name: str) -> bool:
        """True when `name` is circuit-open or its last resolve failed: a stored verdict for it is not trusted."""
        return name in self._failing or self.circuit_open(name) is not None

    async def _call(self, p, fn, *args):
        """`fn(*args)` on provider `p` behind the breaker. 429 gets one retry after RETRY_429_S; a second 429 or a
        connection failure opens the breaker for `breaker_ttl`. Any success closes it."""
        if (reason := self.circuit_open(p.name)):
            raise CircuitOpen(f"circuit open: {reason}")
        try:
            try:
                out = await fn(*args)
            except httpx.HTTPStatusError as e:
                if not _rate_limited(e):
                    raise
                log.info("provider=%s 429, retrying once in %.1fs", p.name, RETRY_429_S)
                await self.sleep(RETRY_429_S)
                out = await fn(*args)
        except (httpx.HTTPStatusError, *_BREAKER_FAILS) as e:
            if _rate_limited(e) or isinstance(e, _BREAKER_FAILS):
                self._open[p.name] = (self.clock(), why(e))
                log.warning("provider=%s circuit open for %.0fs (%s)", p.name, self.breaker_ttl, why(e))
            raise
        self._open.pop(p.name, None)
        return out

    async def _search_one(self, p, q: str) -> list[Track]:
        t0 = time.monotonic()
        try:
            limit = getattr(p, "search_timeout", self.search_timeout)  # a provider may declare a longer bound
            rows = await asyncio.wait_for(self._call(p, p.search, q), limit)
        except asyncio.TimeoutError:
            log.warning("provider=%s search q=%r timeout after %.1fs", p.name, q, limit)
            return []
        except _FAILS as e:
            log.warning("provider=%s search q=%r error=%s ms=%d", p.name, q, why(e), (time.monotonic() - t0) * 1000)
            return []
        log.info("provider=%s search q=%r %s rows=%d ms=%d", p.name, q, "hit" if rows else "miss", len(rows),
                 (time.monotonic() - t0) * 1000)
        return rows

    async def search_all(self, q: str) -> list[list[Track]]:
        """Every provider searched in parallel, each bounded by `search_timeout`: rows per provider, in
        priority order (a slow or failing provider contributes []). All rows are remembered for fallback."""
        results = await asyncio.gather(*(self._search_one(p, q) for p in self.providers))
        for rows in results:
            self.remember(*rows)
        return list(results)

    async def search(self, q: str) -> list[Track]:
        """Aggregate search: all providers in parallel, same song merged (best quality wins, `also` lists the
        other copies), result cached for SEARCH_CACHE_TTL_S per query."""
        k = " ".join(q.casefold().split())
        hit = self._searches.get(k)
        if hit and self.clock() - hit[0] < SEARCH_CACHE_TTL_S:
            return hit[1]
        merged = merge_rows(await self.search_all(q))
        if merged:  # an empty answer is often a transient failure: do not pin it for a minute
            self._searches[k] = (self.clock(), merged)
            self._searches.move_to_end(k)
            while len(self._searches) > SEARCH_CACHE_MAX:
                self._searches.popitem(last=False)
        return merged

    async def search_primary(self, q: str) -> list[Track]:
        """Search only the primary provider; errors yield []."""
        if not self.providers:
            return []
        rows = await self._search_one(self.providers[0], q)
        self.remember(*rows)
        return rows

    async def match(self, *, title: str, artist: str, duration_ms: int | None = None,
                    isrc: str | None = None) -> list[tuple[Track, str, float]]:
        """Candidates for a recording known only by metadata, best first: (track, "isrc"|"title", score).

        Uses the same parallel provider search as /search, ISRC first (a title query is only made when the
        ISRC found nothing). Ties go to the higher-priority provider, so a secondary-only song still matches."""
        rank = {p.name: i for i, p in enumerate(self.providers)}
        out: list[tuple[Track, str, float]] = []
        seen: set[str] = set()
        queries = ([isrc] if isrc else []) + ([f"{artist} {title}".strip()] if title else [])
        for q in queries:
            for rows in await self.search_all(q):
                for t in rows:
                    sc = score_match(t, title=title, artist=artist, duration_ms=duration_ms, isrc=isrc)
                    if sc and t.key not in seen and sc[1] >= MATCH_MIN_SCORE:
                        seen.add(t.key)
                        out.append((t, sc[0], sc[1]))
            if any(by == "isrc" for _t, by, _s in out):
                break
        return sorted(out, key=lambda x: (-x[2], rank.get(x[0].provider, 99),
                                          _unknown_last(dur_diff(x[0].duration_ms, duration_ms))))

    @classmethod
    def default(cls, client: httpx.AsyncClient, index=None, spec: str | None = None) -> "Resolver":
        """Providers from LISTEN_PROVIDERS (default DEFAULT_PROVIDERS), in that priority order, plus the yt-dlp
        last resort for YouTube Music keys (lossy, used only where the caller allows it)."""
        from .ytdlp import YtDlpProvider
        return cls(build_providers(client, spec), index=index, lossy=YtDlpProvider())

    async def verify(self, url: str, headers: dict[str, str] | None = None):
        """flac.Verdict for the bytes behind `url` (memoised by URL+headers for VERIFY_MEMO_TTL_S; transient failures are not)."""
        memo_key = (url, tuple(sorted((headers or {}).items())))
        hit = self._verdicts.get(memo_key)
        if hit is not None:
            v, when = hit
            if self.clock() - when < VERIFY_MEMO_TTL_S:
                self._verdicts.move_to_end(memo_key)
                return v
            self._verdicts.pop(memo_key, None)
        if self.verifier is None:
            raise RuntimeError("Resolver.verifier is not set")
        v = await self.verifier(url, headers or {})
        if v.format != "unknown":
            self._verdicts[memo_key] = (v, self.clock())
            while len(self._verdicts) > VERIFY_MEMO_MAX:
                self._verdicts.popitem(last=False)
        return v

    def _provider(self, name: str):
        return next((p for p in self.providers if p.name == name), None)

    async def _serve(self, key: str, p, id: str, since: float | None = None, require_flac: bool = False) -> Resolved:
        t0 = time.monotonic()
        try:
            r = await self._call(p, p.resolve, id)
            if require_flac:
                v = await self.verify(r.url, r.headers)
                if not v.ok:  # e.g. an mp4 labelled flac: reject, the caller falls through to the next provider
                    raise NotLossless(v.format)
        except CircuitOpen:
            raise
        except _FAILS:
            self._failing.add(p.name)
            self._healthy.discard(p.name)
            raise
        self._failing.discard(p.name)
        self._healthy.add(p.name)
        log.info("provider=%s resolve key=%s id=%s hit ms=%d", p.name, key, id, (time.monotonic() - t0) * 1000)
        # `since`: a cache hit keeps its original timestamp, so the TTL counts from when the choice was
        # made (and a recovered primary is re-checked on schedule), not from the last time it was used.
        self._served[key] = (p.name, id, self.clock() if since is None else since)
        return Resolved(url=r.url, headers=r.headers, provider=p.name, key=f"{p.name}:{id}")

    async def _search_other(self, p, meta: Track) -> list[Track]:
        found: list[Track] = []
        for q in ([meta.isrc] if meta.isrc else []) + [f"{meta.artist} {meta.title}".strip()]:
            try:
                limit = getattr(p, "search_timeout", self.search_timeout)
                rows = await asyncio.wait_for(self._call(p, p.search, q), limit)
                found = fallback_candidates(rows, meta)
            except asyncio.TimeoutError:
                log.warning("fallback search on %s timeout after %.1fs", p.name, limit)
                continue
            except _FAILS as e:
                log.warning("fallback search on %s failed: %s", p.name, why(e))
                continue
            if found:
                break
        return found

    async def resolve(self, key: str, hint: Track | None = None, require_flac: bool = False,
                      allow_lossy: bool = False) -> Resolved:
        """Lossless chain first (see `_resolve_lossless`). Only if that raises NoProvider, and only when the caller
        passes `allow_lossy`, the last-resort lossy source is tried for keys it accepts (ytm:...). Its answer has
        `provider == self.lossy.name` and is never FLAC-verified or cached; `require_flac` applies to the
        lossless chain only. A key the lossless chain can serve never reaches the lossy source."""
        if (allow_lossy and hint is None and self.lossy is not None and self.lossy.accepts(key)
                and key not in self._served and self.known(key) is None):
            # raw ytm key the client never described: recover title/artist so the lossless chain can search
            if (recovered := await self.lossy.fetch_metadata(key)) is not None:
                self.remember(recovered)
        try:
            return await self._resolve_lossless(key, hint=hint, require_flac=require_flac)
        except NoProvider as e:
            if not allow_lossy or self.lossy is None or not self.lossy.accepts(key):
                raise
            tried = e.tried
        try:
            return await self.lossy.resolve_key(key)
        except NoProvider as e2:
            raise NoProvider(key, tried + e2.tried) from None

    async def _resolve_lossless(self, key: str, hint: Track | None = None, require_flac: bool = False) -> Resolved:
        """Resolve `key`; if its provider cannot serve it, find the same recording on the other providers.

        `hint` (or an earlier search) supplies the title/artist/duration that fallback needs. The successful
        provider is remembered per key for RESOLVE_CACHE_TTL_S, so a dead provider is not retried each time.
        The key the caller uses never changes; `Resolved.provider` says who actually serves it.
        `require_flac`: every candidate stream must verify as FLAC (magic bytes) or the next provider is tried."""
        if hint is not None:
            self.remember(hint)
        tried: list[dict] = []
        attempted: set[str] = set()
        prefix, _, id = key.partition(":")

        if (c := self._served.get(key)) and self.clock() - c[2] < RESOLVE_CACHE_TTL_S and (p := self._provider(c[0])):
            attempted.add(p.name)
            try:
                return await self._serve(key, p, c[1], since=c[2], require_flac=require_flac)
            except _FAILS as e:
                if not isinstance(e, CircuitOpen):
                    self._served.pop(key, None)
                tried.append(note(p.name, e))

        named = self._provider(prefix)
        if named is None:
            tried.append({"provider": prefix, "error": "unknown provider"})
        elif named.name not in attempted:
            attempted.add(named.name)
            try:
                return await self._serve(key, named, id, require_flac=require_flac)
            except _FAILS as e:
                tried.append(note(named.name, e))
                log.info("%s cannot serve %s (%s); trying other providers", named.name, key, why(e))

        meta = self.known(key)
        if meta is None:
            tried.append({"provider": "*", "error": "no title/artist/duration known for fallback search"})
            raise NoProvider(key, tried)
        for p in self.providers:
            if p.name in attempted:
                continue
            if (reason := self.circuit_open(p.name)):
                tried.append({"provider": p.name, "error": f"circuit open: {reason}"})
                continue
            candidates = await self._search_other(p, meta)
            if not candidates:
                tried.append({"provider": p.name, "error": f"no match for {meta.artist} - {meta.title} within 2000 ms"})
                continue
            for t in candidates[:MAX_FALLBACK_TRIES]:
                try:
                    return await self._serve(key, p, t.id, require_flac=require_flac)
                except _FAILS as e:
                    tried.append(note(p.name, e))
        raise NoProvider(key, tried)
