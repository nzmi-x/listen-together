"""Websocket glue: URL building, hello + pump, reconnect loop."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from urllib.parse import quote, urlencode, urlsplit

import httpx

from .branding import CLIENT_NAME, CLIENT_PREFIX, LOG_TAG
from .follower import Follower, Stream

log = logging.getLogger(f"{LOG_TAG}.session")
PING_EVERY_S = 10


def ws_url(session_base: str, code: str, client_id: str, name: str = CLIENT_NAME, bot_key: str | None = None) -> str:
    """With `bot_key` the socket attaches as the room's bot renderer (never log this URL: it carries the key)."""
    u = urlsplit(session_base)
    scheme = "wss" if u.scheme == "https" else "ws"
    q = {"room": code, "name": name, "client": client_id}
    if bot_key:
        q.update(renderer="bot", key=bot_key)
    return f"{scheme}://{u.netloc}{u.path.rstrip('/')}/ws?" + urlencode(q)


def lobby_url(session_base: str, bot_key: str, client_id: str, name: str = CLIENT_NAME) -> str:
    """The bot's room-less renderer socket (carries the key: never log this URL)."""
    u = urlsplit(session_base)
    scheme = "wss" if u.scheme == "https" else "ws"
    return f"{scheme}://{u.netloc}{u.path.rstrip('/')}/ws?" + urlencode(
        {"renderer": "bot", "key": bot_key, "name": name, "client": client_id})


def new_client_id() -> str:
    return CLIENT_PREFIX + secrets.token_hex(4)


def make_resolver(origin_base: str, http: httpx.AsyncClient, timeout: float | None = None):
    async def resolve(key: str, hint: dict | None = None) -> Stream:
        kw = {"timeout": timeout} if timeout is not None else {}
        params = {}
        if hint:
            for name in ("title", "artist", "durationMs"):
                value = hint.get(name)
                if value:
                    params[name] = value
        r = await http.get(f"{origin_base}/stream/{quote(key, safe=':')}", params=params or None, **kw)
        r.raise_for_status()
        j = r.json()
        return Stream(url=j["url"], headers=j.get("headers") or {}, format=j.get("format"))
    return resolve


async def pump(ws, follower: Follower, name: str = CLIENT_NAME, on_bot=None, on_open=None) -> None:
    """Hello, then feed every event to the follower; `bot.*` commands go to `on_bot`. Never raises on bad frames."""
    await ws.send(json.dumps({"type": "hello", "name": name}))
    if on_open is not None:
        try:
            await on_open()
        except Exception:
            log.exception("on_open failed")
    async for raw in ws:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(msg, dict):
            continue
        try:
            if on_bot is not None and str(msg.get("type", "")).startswith("bot."):
                await on_bot(msg)  # never raises (BotController.handle catches everything)
            else:
                await follower.on_message(msg)
        except Exception:  # a bad event must not take the room down
            log.exception("event handling failed type=%s", msg.get("type"))


async def ping_loop(ws, follower: Follower) -> None:
    while True:
        await asyncio.sleep(PING_EVERY_S)
        await ws.send(json.dumps({"type": "ping", "t0": follower.clock()}))


TICK_S = 0.25  # fine enough for the 1.5 s fast-seek window and for catching up after a start


async def tick_loop(follower: Follower) -> None:
    while True:
        await asyncio.sleep(TICK_S)
        try:
            await follower.tick()
        except Exception:
            log.exception("tick failed")


class RoomSession:
    """Keeps a follower attached to one room, reconnecting with backoff until stopped."""

    def __init__(self, url: str, follower: Follower, connect, on_gone=None):
        self.url, self.follower, self.connect, self.on_gone = url, follower, connect, on_gone
        self.controller = None  # a BotController: handles bot.* commands and reports bot.state
        self.ws = None
        self._tasks: list[asyncio.Task] = []

    async def send(self, msg: dict) -> None:
        if self.ws is None:
            raise ConnectionError("room socket is not connected")
        await self.ws.send(json.dumps(msg))

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run(), name="room-ws"),
                       asyncio.create_task(tick_loop(self.follower), name="room-tick")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*self._tasks, return_exceptions=True), timeout=5)
        except TimeoutError:
            log.warning("room session stop: tasks outlived cancel; abandoning them")
        await self.follower.aclose()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with self.connect(self.url) as ws:
                    log.info("connected to room")
                    delay = 1.0
                    self.ws = ws
                    pinger = asyncio.create_task(ping_loop(ws, self.follower))
                    c = self.controller
                    try:
                        await pump(ws, self.follower, on_bot=c.handle if c else None, on_open=c.on_open if c else None)
                    finally:
                        pinger.cancel()
                        self.ws = None
                code = getattr(ws, "close_code", None)
                if code == 4404:
                    raise _RoomGone
                log.warning("room socket closed (code=%s); reconnecting in %.0fs", code, delay)
            except _RoomGone:
                log.warning("room no longer exists; leaving")
                if self.on_gone:
                    asyncio.create_task(self.on_gone())
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network error, abnormal close, ...
                if getattr(getattr(e, "rcvd", None), "code", None) == 4404:  # unknown room: accepted, then closed
                    log.warning("room no longer exists; leaving")
                    if self.on_gone:
                        asyncio.create_task(self.on_gone())
                    return
                log.warning("room socket error: %s; reconnecting in %.0fs", type(e).__name__, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)


class _RoomGone(Exception):
    pass


class LobbyLink:
    """The one process-wide socket the room's host commands the bot through. Always connected while the service
    runs (reconnects with backoff); it is not tied to following any room."""

    def __init__(self, url: str, connect, handler, on_open=None):
        self.url, self.connect, self.handler, self.on_open = url, connect, handler, on_open
        self.ws = None
        self.connects = 0
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="lobby-ws")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(self._task, return_exceptions=True), timeout=5)
            except TimeoutError:
                log.warning("lobby stop: task outlived cancel; abandoning it")

    async def send(self, msg: dict) -> None:
        if self.ws is None:
            raise ConnectionError("lobby socket is not connected")
        await self.ws.send(json.dumps(msg))

    async def _run(self) -> None:
        delay = 1.0
        while True:
            wait = delay
            try:
                async with self.connect(self.url) as ws:
                    self.ws = ws
                    self.connects += 1
                    log.info("lobby socket connected")
                    delay = 1.0
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        if self.on_open is not None:
                            await self.on_open()
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                            except (TypeError, ValueError):
                                continue
                            if isinstance(msg, dict):
                                try:
                                    await self.handler(msg)
                                except Exception:  # the controller already catches; belt and braces
                                    log.exception("lobby message failed type=%s", msg.get("type"))
                    finally:
                        pinger.cancel()
                        self.ws = None
                code = getattr(ws, "close_code", None)
                if code == 4403:
                    wait = 60.0  # wrong BOT_KEY: no use hammering the server
                    log.error("lobby socket refused (4403): check BOT_KEY against LISTEN_BOT_KEY")
                else:
                    log.warning("lobby socket closed (code=%s); reconnecting in %.0fs", code, delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                rc = getattr(getattr(e, "rcvd", None), "code", None)
                if rc == 4403:
                    wait = 60.0
                    log.error("lobby socket refused (4403): check BOT_KEY against LISTEN_BOT_KEY")
                else:
                    log.warning("lobby socket error: %s; reconnecting in %.0fs", type(e).__name__, delay)
            await asyncio.sleep(wait)
            delay = min(delay * 2, 15.0)

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(PING_EVERY_S)
            await ws.send(json.dumps({"type": "ping", "t0": 0}))
