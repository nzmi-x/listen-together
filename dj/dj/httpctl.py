"""Loopback bot-control HTTP API (BOT_HTTP_PORT): a direct path to the bot process for cold start.

Bound to 127.0.0.1 only. Every route needs `X-Bot-Token: <BOT_CONTROL_TOKEN>` (constant-time compare); the token and
port never appear in a URL. JSON in, JSON out; a bad body is 422 {"error": ...} and never carries exception text.

    POST /start  {"code": "<party code>"}  -> {"ok": true, "following": true}; 409 {"error": "no voice channel"} when not following
    POST /stop   {}                         -> {"ok": true}            silence only: stays a member, stays in voice
    POST /volume {"percent": 0..100}        -> {"ok": true, "volume": n}
    POST /mute   {"muted": bool}            -> {"ok": true, "muted": bool}
    GET  /state                             -> controller.state()
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging

from aiohttp import web

from .branding import LOG_TAG

log = logging.getLogger(f"{LOG_TAG}.http")
HOST = "127.0.0.1"
TOKEN_HEADER = "X-Bot-Token"
MAX_BODY = 4096


def _err(status: int, error: str) -> web.Response:
    return web.json_response({"error": error}, status=status)


def make_app(controller, token: str, normalize_code) -> web.Application:
    """`controller` is a BotController (or a fake with the same methods); `normalize_code` is bot.normalize_code."""
    if not token:
        raise ValueError("a control token is required")
    want = token.encode()

    @web.middleware
    async def auth(request: web.Request, handler):
        got = request.headers.get(TOKEN_HEADER, "").encode()
        if not hmac.compare_digest(got, want):
            return _err(401, "unauthorized")
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception:
            log.exception("http %s %s failed", request.method, request.path)
            return _err(500, "internal error")

    async def body(request: web.Request) -> dict | None:
        if request.content_length is not None and request.content_length > MAX_BODY:
            return None
        raw = await request.read()
        if len(raw) > MAX_BODY:
            return None
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    async def start(request: web.Request) -> web.Response:
        data = await body(request)
        if data is None:
            return _err(422, "body must be a JSON object")
        raw = data.get("code")
        code = normalize_code(raw) if isinstance(raw, str) else None
        if code is None:
            return _err(422, "code must be a party code")
        log.info("http start")
        try:
            following = bool(await asyncio.wait_for(controller.start(code, None), timeout=25))
        except TimeoutError:
            log.warning("http start timed out")
            return _err(409, "bot start timed out; try again")
        await controller.report()
        if not following:
            err = getattr(controller, "last_error", None)
            return _err(409, err[1] if err else "no voice channel")
        return web.json_response({"ok": True, "following": following})

    async def stop(request: web.Request) -> web.Response:
        if await body(request) is None:
            return _err(422, "body must be a JSON object")
        log.info("http stop")
        if controller.follower is not None:
            await controller.silence()  # audio only: the party session stays attached, voice stays
            await controller.report()
        return web.json_response({"ok": True})

    async def volume(request: web.Request) -> web.Response:
        data = await body(request)
        if data is None:
            return _err(422, "body must be a JSON object")
        pct = data.get("percent")
        if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
            return _err(422, "percent must be an integer 0-100")
        log.info("http volume percent=%d", pct)
        controller.set_volume(pct)
        await controller.report()
        return web.json_response({"ok": True, "volume": pct})

    async def mute(request: web.Request) -> web.Response:
        data = await body(request)
        if data is None:
            return _err(422, "body must be a JSON object")
        muted = data.get("muted")
        if not isinstance(muted, bool):
            return _err(422, "muted must be a boolean")
        log.info("http mute muted=%s", muted)
        controller.set_muted(muted)
        await controller.report()
        return web.json_response({"ok": True, "muted": muted})

    async def state(request: web.Request) -> web.Response:
        return web.json_response(controller.state())

    app = web.Application(middlewares=[auth], client_max_size=MAX_BODY)
    app.add_routes([web.post("/start", start), web.post("/stop", stop), web.post("/volume", volume),
                    web.post("/mute", mute), web.get("/state", state)])
    return app


class ControlServer:
    """Runs make_app() on 127.0.0.1:port. start() is idempotent; stop() tears it down."""

    def __init__(self, app: web.Application, port: int, host: str = HOST):
        self.app, self.port, self.host = app, port, host
        self._runner: web.AppRunner | None = None

    @property
    def running(self) -> bool:
        return self._runner is not None

    async def start(self) -> None:
        if self._runner is not None:
            return
        runner = web.AppRunner(self.app, access_log=None)  # no access log: nothing request-derived in the journal
        await runner.setup()
        try:
            await web.TCPSite(runner, self.host, self.port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        log.info("control API listening on loopback")

    async def stop(self) -> None:
        r, self._runner = self._runner, None
        if r is not None:
            await r.cleanup()
