"""FastAPI session service: room registry + /ws fan-out."""
from __future__ import annotations

import json
import secrets
import time
import uuid
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from . import protocol as p
from .room import Room

# Room codes: 6 chars, no vowels (can't spell words), no look-alikes.
ALPHABET = "BCDFGHJKLMNPQRSTVWXZ23456789"
CODE_LEN = 6
EMPTY_TTL_MS = 10 * 60 * 1000  # empty rooms (queue intact) linger so people can come back
MAX_FRAME_BYTES = 64 * 1024
MAX_ROOMS = 1000


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Registry:
    def __init__(self, clock: Callable[[], int] = now_ms):
        self.clock = clock
        self.rooms: dict[str, Room] = {}
        self.conns: dict[str, dict[str, WebSocket]] = {}  # code -> member id -> socket
        self.empty_since: dict[str, int] = {}

    def _reap(self) -> None:
        now = self.clock()
        for code, since in list(self.empty_since.items()):
            if now - since > EMPTY_TTL_MS:
                self.rooms.pop(code, None)
                self.conns.pop(code, None)
                del self.empty_since[code]

    def create(self) -> Room:
        self._reap()
        if len(self.rooms) >= MAX_ROOMS:
            raise HTTPException(503, "too many rooms")
        while True:
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
            if code not in self.rooms:
                break
        self.rooms[code] = Room(code=code)
        self.conns[code] = {}
        self.empty_since[code] = self.clock()
        return self.rooms[code]

    def get(self, code: str) -> Room | None:
        self._reap()
        return self.rooms.get(code.upper())


async def _send(ws: WebSocket, msg: dict) -> None:
    try:
        await ws.send_text(json.dumps(msg))
    except Exception:  # peer already gone; its own handler cleans up
        pass


async def _dispatch(reg: Registry, room: Room, sender: str, events: list) -> None:
    conns = reg.conns[room.code]
    for target, msg in events:
        if target == "sender":
            ids = [sender]
        elif target == "others":
            ids = [i for i in conns if i != sender]
        else:
            ids = list(conns)
        for i in ids:
            if i in conns:
                out = {**msg, "you": i} if msg.get("type") == "state" else msg
                await _send(conns[i], out)


def create_app(clock: Callable[[], int] = now_ms) -> FastAPI:
    app = FastAPI(title="listen-together session")
    reg = Registry(clock)
    app.state.registry = reg

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "rooms": len(reg.rooms)}

    @app.post("/rooms", status_code=201)
    async def new_room():
        return {"code": reg.create().code}

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket, room: str, name: str = "guest", client: str | None = None):
        """`room=CODE` joins an existing room, `room=new` creates one.
        `client=<stable id>` lets a reconnect keep its seat and host role."""
        await ws.accept()
        r = reg.create() if room == "new" else reg.get(room)
        if r is None:
            await ws.close(code=4404, reason="unknown room")
            return
        mid = (client or "")[:64] or uuid.uuid4().hex[:12]
        conns = reg.conns[r.code]
        if (old := conns.get(mid)) is not None:  # stale socket from the same client
            conns[mid] = ws
            try:
                await old.close(code=4000, reason="replaced by newer connection")
            except Exception:
                pass
        else:
            conns[mid] = ws
        reg.empty_since.pop(r.code, None)

        events = r.apply({"type": "join", "name": name}, clock(), mid)
        if events and events[0][1].get("type") == "error":  # room_full
            await _send(ws, events[0][1])
            conns.pop(mid, None)
            await ws.close(code=4403)
            return
        await _dispatch(reg, r, mid, events)
        try:
            while True:
                raw = await ws.receive_text()
                if len(raw) > MAX_FRAME_BYTES:
                    await _send(ws, p.Error(code="too_large", message="frame too large").model_dump())
                    continue
                try:
                    msg = json.loads(raw)
                    assert isinstance(msg, dict)
                except (ValueError, AssertionError):
                    await _send(ws, p.Error(code="bad_message", message="expected a JSON object").model_dump())
                    continue
                await _dispatch(reg, r, mid, r.apply(msg, clock(), mid))
        except WebSocketDisconnect:
            pass
        finally:
            if conns.get(mid) is ws:  # a replaced socket must not evict the new one
                del conns[mid]
                await _dispatch(reg, r, mid, r.apply({"type": "leave"}, clock(), mid))
                if not r.members:
                    reg.empty_since[r.code] = clock()

    return app


def factory() -> FastAPI:
    """uvicorn --factory session.main:factory"""
    return create_app()
