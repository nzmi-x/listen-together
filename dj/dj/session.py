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


def ws_url(session_base: str, code: str, client_id: str, name: str = CLIENT_NAME) -> str:
    u = urlsplit(session_base)
    scheme = "wss" if u.scheme == "https" else "ws"
    return f"{scheme}://{u.netloc}{u.path.rstrip('/')}/ws?" + urlencode({"room": code, "name": name, "client": client_id})


def new_client_id() -> str:
    return CLIENT_PREFIX + secrets.token_hex(4)


def make_resolver(origin_base: str, http: httpx.AsyncClient):
    async def resolve(key: str) -> Stream:
        r = await http.get(f"{origin_base}/stream/{quote(key, safe=':')}")
        r.raise_for_status()
        j = r.json()
        return Stream(url=j["url"], headers=j.get("headers") or {}, format=j.get("format"))
    return resolve


async def pump(ws, follower: Follower, name: str = CLIENT_NAME) -> None:
    """Passive listener: hello, then feed every event to the follower. Never raises on bad frames."""
    await ws.send(json.dumps({"type": "hello", "name": name}))
    async for raw in ws:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(msg, dict):
            continue
        try:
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
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run(), name="room-ws"),
                       asyncio.create_task(tick_loop(self.follower), name="room-tick")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.follower.aclose()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with self.connect(self.url) as ws:
                    log.info("connected to room")
                    delay = 1.0
                    pinger = asyncio.create_task(ping_loop(ws, self.follower))
                    try:
                        await pump(ws, self.follower)
                    finally:
                        pinger.cancel()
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
