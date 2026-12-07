"""Knock state: pending knocks (ask), single-use admit tokens, per-pair rate limit. In memory."""
from __future__ import annotations

import secrets
from collections import deque

KNOCK_TTL_MS = 60_000   # a pending knock the host must answer within this long
TOKEN_TTL_MS = 60_000   # admit token lifetime
GRANT_TTL_MS = 60_000   # an /admit grant waits this long for the user's room socket
RESULT_TTL_MS = 60_000  # a knockResult nobody was connected to receive waits for the lobby socket
RATE_LIMIT = 5
RATE_WINDOW_MS = 60_000


class Knocks:
    def __init__(self):
        self.pending: dict[tuple[str, str], dict] = {}  # (room code, knocker) -> {host, at}
        self.tokens: dict[str, dict] = {}               # token -> {code, user, host, exp}
        self.hits: dict[tuple[str, str], deque[int]] = {}
        self.grants: dict[tuple[str, str], int] = {}    # (room code, user) -> expiry: admitted, socket not yet opened
        self.results: dict[str, list[tuple[int, dict]]] = {}  # user -> undelivered (expiry, knockResult)

    def allow(self, key: tuple[str, str], now: int) -> bool:
        """Sliding-window limiter; every attempt counts, including denied ones."""
        q = self.hits.setdefault(key, deque())
        while q and now - q[0] >= RATE_WINDOW_MS:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return False
        q.append(now)
        return True

    def add_pending(self, code: str, knocker: str, host: str, now: int) -> bool:
        """False when a live pending knock already exists (no second prompt for the host)."""
        cur = self.pending.get((code, knocker))
        if cur and cur["host"] == host and now - cur["at"] < KNOCK_TTL_MS:
            return False
        self.pending[(code, knocker)] = {"host": host, "at": now}
        return True

    def pop_pending(self, code: str, knocker: str, host: str, now: int) -> str:
        """-> "ok" | "none" | "expired"."""
        cur = self.pending.pop((code, knocker), None)
        if cur is None or cur["host"] != host:
            return "none"
        return "expired" if now - cur["at"] >= KNOCK_TTL_MS else "ok"

    def issue(self, code: str, user: str, host: str, now: int) -> str:
        for t in [t for t, v in self.tokens.items() if v["exp"] <= now]:
            del self.tokens[t]
        tok = secrets.token_urlsafe(18)
        self.tokens[tok] = {"code": code, "user": user, "host": host, "exp": now + TOKEN_TTL_MS}
        return tok

    def consume(self, token: str, code: str, user: str, now: int) -> bool:
        """Single use: valid only for the knocking user and this room, within the TTL."""
        v = self.tokens.get(token)
        if v is None or v["code"] != code or v["user"] != user or v["exp"] <= now:
            return False
        del self.tokens[token]
        return True

    def grant(self, code: str, user: str, now: int) -> None:
        """Remember that `user` was admitted to `code`: their next room socket is let in (once)."""
        for k in [k for k, exp in self.grants.items() if exp <= now]:
            del self.grants[k]
        self.grants[(code, user)] = now + GRANT_TTL_MS

    def take_grant(self, code: str, user: str, now: int) -> bool:
        exp = self.grants.pop((code, user), 0)
        return exp > now

    def stash(self, user: str, msg: dict, now: int) -> None:
        q = [r for r in self.results.get(user, []) if r[0] > now]
        q.append((now + RESULT_TTL_MS, msg))
        self.results[user] = q[-5:]

    def drain(self, user: str, now: int) -> list[dict]:
        return [m for exp, m in self.results.pop(user, []) if exp > now]

    def revoke(self, code: str, user: str) -> None:
        """`user`'s access to room `code` was withdrawn: drop their grant, unspent tokens and pending knock."""
        self.grants.pop((code, user), None)
        self.pending.pop((code, user), None)
        for t in [t for t, v in self.tokens.items() if v["code"] == code and v["user"] == user]:
            del self.tokens[t]

    def purge_pair(self, a: str, b: str) -> None:
        """Friendship ended: drop any pending knock or token between the two (either direction)."""
        pair = {a, b}
        for k in [k for k, v in self.pending.items() if {k[1], v["host"]} == pair]:
            del self.pending[k]
        for t in [t for t, v in self.tokens.items() if {v["user"], v["host"]} == pair]:
            del self.tokens[t]
