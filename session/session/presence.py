"""Live-socket presence: a user is online while a socket has pinged within the window."""
from __future__ import annotations

PRESENCE_WINDOW_MS = 90_000


class Presence:
    def __init__(self, window_ms: int = PRESENCE_WINDOW_MS):
        self.window = window_ms
        self.sockets: dict[str, dict[int, int]] = {}  # userId -> {socket id -> last ping ms}

    def register(self, uid: str, sid: int, now: int) -> None:  # connecting counts as a first ping
        self.sockets.setdefault(uid, {})[sid] = now

    def touch(self, uid: str, sid: int, now: int) -> None:
        if sid in self.sockets.get(uid, {}):
            self.sockets[uid][sid] = now

    def drop(self, uid: str, sid: int) -> None:
        s = self.sockets.get(uid)
        if s is not None:
            s.pop(sid, None)
            if not s:
                del self.sockets[uid]

    def online(self, uid: str, now: int) -> bool:
        return any(now - t <= self.window for t in self.sockets.get(uid, {}).values())
