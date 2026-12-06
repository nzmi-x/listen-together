"""FastAPI addon: manifest, search, stream (JSON), audio (relay), healthz."""
from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import flac
from .resolver import Resolver

_FORWARD = ("content-range", "content-length", "accept-ranges", "etag", "last-modified")
_MIME = {"flac": "audio/flac", "mp4": "audio/mp4"}


def create_app(resolver=None, client: httpx.AsyncClient | None = None, token: str | None = None,
               cache=None) -> FastAPI:
    token = token or os.environ.get("LISTEN_TOKEN") or "dev"
    state: dict = {"client": client, "resolver": resolver, "verdicts": {}}

    def http() -> httpx.AsyncClient:
        if state["client"] is None:
            state["client"] = httpx.AsyncClient(follow_redirects=True, timeout=30)
        return state["client"]

    def res() -> Resolver:
        if state["resolver"] is None:
            state["resolver"] = Resolver.default(http())
        return state["resolver"]

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if client is None and state["client"] is not None:
            await state["client"].aclose()

    app = FastAPI(title="listen-together origin", lifespan=lifespan)
    app.state.cache = cache

    def auth(t: str) -> None:
        if not hmac.compare_digest(t.encode(), token.encode()):
            raise HTTPException(404)

    async def verdict(key: str, r) -> flac.Verdict:
        memo = state["verdicts"]
        if key not in memo:
            if len(memo) > 1024:
                memo.pop(next(iter(memo)))
            v = await flac.verify(r.url, r.headers, client=http())
            if v.format != "unknown":  # don't memoise transient failures
                memo[key] = v
            return v
        return memo[key]

    async def resolve_or_404(key: str):
        try:
            return await res().resolve(key)
        except (KeyError, httpx.HTTPError, ValueError) as e:
            raise HTTPException(404, f"cannot resolve {key}: {e}")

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

    @app.get("/addon/{t}/stream/{id:path}")
    async def stream(t: str, id: str):
        auth(t)
        r = await resolve_or_404(id)
        v = await verdict(id, r)
        if not v.ok:
            return JSONResponse({"error": "upstream bytes failed lossless verification", "detected": v.format}, status_code=502,
                                headers={"Cache-Control": "no-store"})
        i = v.info
        quality = f"{i.bit_depth}-bit/{i.sample_rate / 1000:g}kHz"
        return JSONResponse({"url": r.url, "format": "flac", "quality": quality, "sampleRate": i.sample_rate,
                             "bitDepth": i.bit_depth, "headers": r.headers},
                            headers={"Cache-Control": "private, max-age=30"})

    @app.get("/addon/{t}/audio/{id:path}")
    async def audio(t: str, id: str, request: Request):
        auth(t)
        r = await resolve_or_404(id)
        v = await verdict(id, r)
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
        headers = {k: up.headers[k] for k in _FORWARD if k in up.headers}
        headers["Cache-Control"] = "private, max-age=60"
        # Only ever claim audio/flac for bytes verified as FLAC.
        ctype = _MIME.get(v.format, "application/octet-stream") if v.format in ("flac", "mp4") \
            else "application/octet-stream"
        return StreamingResponse(up.aiter_bytes(), status_code=up.status_code, headers=headers,
                                 media_type=ctype, background=_Close(up))

    return app


class _Close:
    def __init__(self, resp: httpx.Response):
        self.resp = resp

    async def __call__(self):
        await self.resp.aclose()


def factory() -> FastAPI:
    """uvicorn --factory origin.app:factory"""
    return create_app()
