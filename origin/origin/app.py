"""FastAPI addon: manifest, search, stream (JSON), audio (relay), healthz."""
from __future__ import annotations

import hmac
import json
import os
from typing import Any
from contextlib import asynccontextmanager

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from . import flac, ytdlp
from .accesslog import AudioLog
from .ingest import IngestRequest, Ingestor
from .resolver import NoProvider, Resolver, Track
from .tracks import MatchCache
from .warm import MAX_PER_CALL, QueueFull, Warmer

_FORWARD = ("content-range", "content-length", "accept-ranges", "etag", "last-modified")
_MIME = {"flac": "audio/flac", "mp4": "audio/mp4", "mp3": "audio/mpeg", "ogg": "audio/ogg", "webm": "audio/webm"}


class WarmRequest(BaseModel):
    tracks: list[Any] = Field(max_length=MAX_PER_CALL)  # items are validated one by one (bad ones are `rejected`)


class AmbiguousId(Exception):
    """A bare id (no "provider:" prefix) that does not map to exactly one known track."""

    def __init__(self, providers: list[str]):
        super().__init__("ambiguous id")
        self.providers = providers


class MatchRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    artist: str = Field(default="", max_length=300)
    durationMs: int | None = Field(default=None, ge=0)
    isrc: str | None = Field(default=None, max_length=32)
    key: str | None = Field(default=None, max_length=200)  # the caller's own (e.g. ytm:) key, remembered for fallback


MAX_MATCH_TRIES = 3


def create_app(resolver=None, client: httpx.AsyncClient | None = None, token: str | None = None,
               cache=None, library=None, index=None, matches=None) -> FastAPI:
    token = token or os.environ.get("LISTEN_TOKEN") or "dev"
    state: dict = {"client": client, "resolver": resolver, "verdicts": {}, "matches": matches or MatchCache(
        index.path.with_name("matches.json") if index is not None else None, persist=index is not None)}

    def http() -> httpx.AsyncClient:
        if state["client"] is None:
            state["client"] = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60, connect=10))
        return state["client"]

    def res() -> Resolver:
        if state["resolver"] is None:
            state["resolver"] = Resolver.default(http(), index=index)
        r = state["resolver"]
        if getattr(r, "verifier", 1) is None:  # a real Resolver: let it check magic bytes before serving
            r.verifier = lambda url, headers: flac.verify(url, headers, client=http())
        return r

    @asynccontextmanager
    async def lifespan(_app):
        if app.state.warmer is not None:
            app.state.warmer.start()
        try:
            yield
        finally:
            if app.state.warmer is not None:
                await app.state.warmer.stop()
        if client is None and state["client"] is not None:
            await state["client"].aclose()

    app = FastAPI(title="listen-together origin", lifespan=lifespan)
    app.add_middleware(AudioLog)
    app.state.cache = cache
    app.state.library = library
    app.state.warmer = None
    if cache is not None and library is not None:
        cache.protected = library.digests  # library copies are never LRU-evicted
    app.state.stats = {"cache_hits": 0, "cache_misses": 0}
    inflight: set[str] = set()

    async def warm(key: str) -> None:
        if cache is None or key in inflight:
            return
        inflight.add(key)
        try:
            prov, _, tid = key.partition(":")
            await cache.prefetch(Track(key=key, provider=prov, id=tid, title="", artist="", album="",
                                       duration_ms=0), res(), client=http())
        except Exception:  # background warm-up must never take the app down
            pass
        finally:
            inflight.discard(key)

    def auth(t: str) -> None:
        if not hmac.compare_digest(t.encode(), token.encode()):
            raise HTTPException(404)

    async def verdict(key: str, r) -> flac.Verdict:
        if hasattr(res(), "verify") and res().verifier is not None:
            return await res().verify(r.url, r.headers)  # shared, URL-keyed memo: no second probe
        memo = state["verdicts"]
        if key not in memo:
            if len(memo) > 1024:
                memo.pop(next(iter(memo)))
            v = await flac.verify(r.url, r.headers, client=http())
            if v.format != "unknown":  # don't memoise transient failures
                memo[key] = v
            return v
        return memo[key]

    def make_hint(key: str, title, artist, duration_ms, isrc) -> Track | None:
        """Optional ?title=&artist=&durationMs=[&isrc=] so fallback works for a key this process never saw in a search."""
        if not (title and artist and duration_ms is not None):
            return None
        prov, _, tid = key.partition(":")
        return Track(key=key, provider=prov, id=tid, title=title[:300], artist=artist[:300], album="",
                     duration_ms=max(int(duration_ms), 0), isrc=(isrc or None))

    def is_lossy(r) -> bool:
        lossy = getattr(res(), "lossy", None)
        return lossy is not None and bool(r.provider) and r.provider == lossy.name

    async def resolve_or_404(key: str, hint: Track | None = None, require_flac: bool = False,
                             allow_lossy: bool = False):
        """`allow_lossy`: after the lossless chain fails, a last-resort lossy source may answer (see is_lossy).
        Only /stream and /audio pass it; /match, prefetch, warm and ingest never do."""
        strict = {"require_flac": True} if require_flac and getattr(res(), "verifier", None) is not None else {}
        if allow_lossy and getattr(res(), "lossy", None) is not None:
            strict["allow_lossy"] = True
        try:
            return await (res().resolve(key, hint=hint, **strict) if hint else res().resolve(key, **strict))
        except NoProvider:
            raise  # -> the handler below: 404 with the `tried` list
        except (KeyError, httpx.HTTPError, ValueError) as e:
            raise HTTPException(404, f"cannot resolve {key}: {e}")

    def canon(id: str) -> str:
        """"provider:id" is canonical. A bare id is accepted only when exactly one known track owns it; with none
        or several it is refused, never guessed (qobuz:N and mono:N can be different songs)."""
        if ":" in id:
            return id
        owners = res().owners(id) if hasattr(res(), "owners") else []
        if len(owners) == 1:
            return owners[0]
        raise AmbiguousId([k.partition(":")[0] for k in owners])

    @app.exception_handler(AmbiguousId)
    async def ambiguous(_req: Request, e: AmbiguousId):
        return JSONResponse({"error": "ambiguous id", "providers": e.providers}, status_code=404,
                            headers={"Cache-Control": "no-store"})

    @app.exception_handler(NoProvider)
    async def no_provider(_req: Request, e: NoProvider):
        return JSONResponse(e.body(), status_code=404, headers={"Cache-Control": "no-store"})

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/addon/{t}/manifest.json")
    async def manifest(t: str):
        auth(t)
        return JSONResponse({
            "id": "listen-together.origin", "name": "Listen Together Origin", "version": "0.1.0",
            "description": "Lossless origin (Qobuz hi-res, Monochrome CD fallback)",
            "resources": ["search", "stream"], "allowDownloads": 1, "checkValidLossless": 0,
        }, headers={"Cache-Control": "public, max-age=60"})

    @app.get("/addon/{t}/search")
    async def search(t: str, q: str):
        auth(t)
        tracks = await res().search(q)
        return JSONResponse({"tracks": [x.to_json() for x in tracks]}, headers={"Cache-Control": "public, max-age=60"})

    @app.api_route("/addon/{t}/stream/{id:path}", methods=["GET", "HEAD"])
    async def stream(t: str, id: str, request: Request, title: str | None = None, artist: str | None = None,
                     durationMs: int | None = None, isrc: str | None = None):
        auth(t)
        id = canon(id)
        if cache is not None and (hit := cache.get(id)) is not None:
            with hit.open("rb") as fh:
                info = flac.parse_streaminfo(fh.read(64))
            if info is not None:  # warmed or played before: point at our own copy, no upstream call
                app.state.stats["cache_hits"] += 1
                base = f"{request.headers.get('x-forwarded-proto') or request.url.scheme}://" \
                       f"{request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc}"
                body = json.dumps({"url": f"{base}/addon/{t}/audio/{id}", "format": "flac",
                                   "quality": f"{info.bit_depth}-bit/{info.sample_rate / 1000:g}kHz",
                                   **flac.quality_fields(info.bit_depth, info.sample_rate),
                                   "sampleRate": info.sample_rate, "bitDepth": info.bit_depth, "headers": {},
                                   "provider": "cache"}, separators=(",", ":")).encode()
                return Response(b"" if request.method == "HEAD" else body, media_type="application/json",
                                headers={"Cache-Control": "private, max-age=30", "Content-Length": str(len(body))})
        try:
            r = await resolve_or_404(id, make_hint(id, title, artist, durationMs, isrc), require_flac=True,
                                     allow_lossy=True)
        except NoProvider as e:
            bad = next((t["detected"] for t in e.tried if t.get("detected")), None)
            if bad is None:
                raise
            # every provider that answered served non-FLAC bytes: say so, never label them flac
            return JSONResponse({"error": "upstream bytes failed lossless verification", "detected": bad,
                                 "tried": e.tried}, status_code=502, headers={"Cache-Control": "no-store"})
        if is_lossy(r):  # last resort: lossy via our relay (googlevideo URLs are IP-bound), never labelled flac
            base = f"{request.headers.get('x-forwarded-proto') or request.url.scheme}://" \
                   f"{request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc}"
            body = json.dumps({"url": f"{base}/addon/{t}/audio/{id}", "format": ytdlp.audio_format(r.url), "lossless": False,
                               "headers": r.headers, "provider": r.provider}, separators=(",", ":")).encode()
            return Response(b"" if request.method == "HEAD" else body, media_type="application/json",
                            headers={"Cache-Control": "no-store", "Content-Length": str(len(body))})
        v = await verdict(id, r)
        if not v.ok:
            return JSONResponse({"error": "upstream bytes failed lossless verification", "detected": v.format}, status_code=502,
                                headers={"Cache-Control": "no-store"})
        i = v.info
        quality = f"{i.bit_depth}-bit/{i.sample_rate / 1000:g}kHz"
        body = json.dumps({"url": r.url, "format": "flac", "quality": quality,
                           **flac.quality_fields(i.bit_depth, i.sample_rate), "sampleRate": i.sample_rate,
                           "bitDepth": i.bit_depth, "headers": r.headers,
                           "provider": r.provider or id.partition(":")[0]}, separators=(",", ":")).encode()
        headers = {"Cache-Control": "private, max-age=30", "Content-Length": str(len(body))}
        # HEAD: identical status/headers to GET, empty body.
        return Response(b"" if request.method == "HEAD" else body, media_type="application/json", headers=headers)

    @app.get("/addon/{t}/prefetch/{id:path}", status_code=202)
    async def prefetch(t: str, id: str, tasks: BackgroundTasks):
        auth(t)
        if cache is None:
            raise HTTPException(501, "cache disabled")
        id = canon(id)
        if (hit := cache.get(id)) is not None:
            with hit.open("rb") as fh:
                info = flac.parse_streaminfo(fh.read(64))
            q = {"bitDepth": info.bit_depth, "sampleRate": info.sample_rate,
                 **flac.quality_fields(info.bit_depth, info.sample_rate)} if info else {}
            return {"status": "cached", **q}
        tasks.add_task(warm, id)
        return {"status": "queued"}

    @app.api_route("/addon/{t}/audio/{id:path}", methods=["GET", "HEAD"])
    async def audio(t: str, id: str, request: Request, tasks: BackgroundTasks, title: str | None = None,
                    artist: str | None = None, durationMs: int | None = None, isrc: str | None = None):
        auth(t)
        id = canon(id)
        if cache is not None and (hit := cache.get(id)) is not None:
            app.state.stats["cache_hits"] += 1
            # Cache only ever holds verified FLAC; FileResponse serves Range natively.
            return FileResponse(hit, media_type="audio/flac", headers={"Cache-Control": "private, max-age=60",
                                                                      "X-Cache": "hit"})
        app.state.stats["cache_misses"] += 1
        r = await resolve_or_404(id, make_hint(id, title, artist, durationMs, isrc), allow_lossy=True)
        # a lossy last-resort URL is not probed: its format comes from the URL, and it is never cached
        v = flac.Verdict(False, ytdlp.audio_format(r.url)) if is_lossy(r) else await verdict(id, r)
        up_headers = {**r.headers, "Accept-Encoding": "identity"}
        if rng := request.headers.get("range"):
            up_headers["Range"] = rng  # forwarded verbatim
        client_ = http()
        try:
            up = await client_.send(client_.build_request("GET", r.url, headers=up_headers), stream=True)
        except httpx.HTTPError as e:
            raise HTTPException(502, str(e))
        if up.status_code >= 400 and up.status_code != 416:
            await up.aclose()
            raise HTTPException(502, f"upstream {up.status_code}")
        head = request.method == "HEAD"
        headers = {k: up.headers[k] for k in _FORWARD if k in up.headers}
        headers["Cache-Control"] = "private, max-age=60"
        # Only ever claim audio/flac for bytes verified as FLAC.
        ctype = _MIME.get(v.format, "application/octet-stream")
        if head:  # same status/headers as GET (content-length, accept-ranges, ...), no body
            await up.aclose()
            headers["X-Cache"] = "miss"
            return Response(status_code=up.status_code, headers=headers, media_type=ctype)
        if cache is not None and v.ok:
            tasks.add_task(warm, id)  # whole file lands in cache for the next request
        tasks.add_task(up.aclose)
        headers["X-Cache"] = "miss"
        return StreamingResponse(up.aiter_bytes(), status_code=up.status_code, headers=headers,
                                 media_type=ctype, background=tasks)

    def ingestor() -> Ingestor:
        if cache is None or library is None:
            raise HTTPException(501, "library disabled")
        if "ingestor" not in state:
            state["ingestor"] = Ingestor(res(), cache, library, http())
        return state["ingestor"]

    def provider_open(name: str) -> bool:
        return bool(getattr(res(), "circuit_open", lambda _n: None)(name))

    async def serves_lossless(key: str) -> tuple | None:
        """(resolved, verdict) when `key`'s own provider serves verified FLAC right now, else None.
        A fallback copy from another provider does not count: /match must not return a key whose provider is dead."""
        prov = key.partition(":")[0]
        if provider_open(prov):
            return None
        try:
            r = await resolve_or_404(key, require_flac=True)
            v = await verdict(key, r)
        except (NoProvider, HTTPException, KeyError, httpx.HTTPError, ValueError):
            return None
        if (r.provider and r.provider != prov) or not v.ok or v.info is None:
            return None
        return r, v

    async def match_row(title: str, artist: str, duration_ms: int | None, isrc: str | None,
                        exclude_providers: frozenset[str] = frozenset()) -> dict | None:
        """The /match logic: cached mapping, else search + guards + stream verification. None if no match.
        A cached mapping whose provider is circuit-open or has been failing is re-verified, never trusted;
        providers in `exclude_providers` are skipped entirely (the warmer after a dead download)."""
        h = MatchCache.hash(title, artist, duration_ms, isrc)
        row = state["matches"].get(h)
        if row is not None and row["key"].partition(":")[0] in exclude_providers:
            row = None
        if row is not None:
            prov = row["key"].partition(":")[0]
            cold = not getattr(res(), "healthy", lambda _n: True)(prov)  # provider never served this process: do not trust cold rows
            if provider_open(prov) or ((cold or getattr(res(), "suspect", lambda _n: False)(prov))
                                       and await serves_lossless(row["key"]) is None):
                row = None   # stale: fall through to a fresh search (the cache is overwritten on success)
        if row is None:
            found = await res().match(title=title, artist=artist, duration_ms=duration_ms, isrc=isrc)
            tries: dict[str, int] = {}   # per provider, so a dead one cannot use up the budget of the next
            for cand, by, score in found:
                if cand.provider in exclude_providers:
                    continue
                if provider_open(cand.provider) or tries.get(cand.provider, 0) >= MAX_MATCH_TRIES:
                    continue
                tries[cand.provider] = tries.get(cand.provider, 0) + 1
                ok = await serves_lossless(cand.key)
                if ok is None:
                    continue
                v = ok[1]
                row = {"key": cand.key, "quality": {"bitDepth": v.info.bit_depth, "sampleRate": v.info.sample_rate},
                       "matchedBy": by, "score": score}
                state["matches"].put(h, row)
                break
        if row is not None and (known := res().known(row["key"])) is not None:
            res().remember(known)  # make sure the matched track is in the index
        return row

    @app.post("/addon/{t}/match")
    async def match(t: str, body: MatchRequest):
        """Map a track known only by metadata (e.g. a YouTube key) to a verified lossless provider key."""
        auth(t)
        row = await match_row(body.title, body.artist, body.durationMs, body.isrc)
        if row is None:
            body_ = {"error": "no match"}
            if skipped := getattr(res(), "open_providers", dict)():   # say which providers were not even asked
                body_["skipped"] = [{"provider": n, "error": f"circuit open: {r}"} for n, r in skipped.items()]
            return JSONResponse(body_, status_code=404, headers={"Cache-Control": "no-store"})
        known = res().known(row["key"])
        if body.key:  # the caller's own key is remembered too, so a later bare /stream/<key> can fall back
            kp, _, kid = body.key.partition(":")
            res().remember(Track(key=body.key, provider=kp, id=kid, title=body.title, artist=body.artist, album="",
                                 duration_ms=body.durationMs or (known.duration_ms if known else 0),
                                 isrc=body.isrc or (known.isrc if known else None)))
        q = row["quality"]
        out = {**row, "id": row["key"], **flac.quality_fields(q["bitDepth"], q["sampleRate"]), "bitDepth": q["bitDepth"],
               "sampleRate": q["sampleRate"]}
        return JSONResponse(out, headers={"Cache-Control": "private, max-age=60"})

    if cache is not None:
        wpath = (library.path.parent if library is not None else cache.root) / "warm.json"
        app.state.warmer = Warmer(cache, match_row, res, http, path=wpath)

    def warmer() -> Warmer:
        if cache is None:
            raise HTTPException(501, "cache disabled")
        return app.state.warmer

    @app.post("/addon/{t}/warm", status_code=202)
    async def warm_request(t: str, body: WarmRequest):
        """Queue metadata for background download. Never accepts keys or URLs."""
        auth(t)
        try:
            return warmer().enqueue(body.tracks)
        except QueueFull:
            return JSONResponse({"error": "warm queue full"}, status_code=429, headers={"Retry-After": "300"})

    @app.get("/addon/{t}/warm/status")
    async def warm_status(t: str):
        auth(t)
        return warmer().status()

    @app.post("/addon/{t}/ingest")
    async def ingest(t: str, body: IngestRequest):
        auth(t)
        code, out = await ingestor().ingest(body)
        return JSONResponse(out, status_code=code)

    @app.get("/addon/{t}/library")
    async def library_list(t: str):
        auth(t)
        ingestor()
        entries = [{"key": k, "id": k, **{f: e[f] for f in ("digest", "quality", "source", "at", "lossy")}}
                   for k, e in sorted(library.all().items())]
        return {"entries": entries}

    @app.api_route("/addon/{t}/library/{key:path}", methods=["GET", "HEAD"])
    async def library_file(t: str, key: str):
        auth(t)
        ingestor()
        e = library.get(key)
        path = cache.blob(e["digest"]) if e else None
        if path is None:
            raise HTTPException(404, "not in library")
        if e["lossy"]:  # audio/flac is only ever claimed for verified lossless copies
            with path.open("rb") as fh:
                ctype = _MIME.get(flac.sniff(fh.read(16)), "application/octet-stream")
            ctype = "application/octet-stream" if ctype == "audio/flac" else ctype
        else:
            ctype = "audio/flac"
        return FileResponse(path, media_type=ctype, headers={"Cache-Control": "private, max-age=60"})

    @app.post("/addon/{t}/upgrade/{key:path}")
    async def upgrade(t: str, key: str):
        auth(t)
        code, out = await ingestor().upgrade(key)
        return JSONResponse(out, status_code=code)

    return app


def factory() -> FastAPI:
    """uvicorn --factory origin.app:factory"""
    import logging
    root = logging.getLogger("origin")
    if not root.handlers:  # uvicorn only configures its own loggers: give ours a handler so INFO shows in the journal
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s:     [%(name)s] %(message)s"))
        root.addHandler(h)
        root.setLevel(logging.INFO)
    from .cache import Cache
    from .library import Library
    from .tracks import TrackIndex, default_path
    library = Library()
    try:
        gb = float(os.environ.get("LISTEN_CACHE_GB", "80"))
    except ValueError:
        gb = 80.0
    return create_app(cache=Cache(max_bytes=int(gb * 1024**3)), library=library, index=TrackIndex(default_path(library.path)))
