"""Friendship edges, per-friend join policy and invite codes.

One edge per pair (symmetric lookup). `policy[x]` is *x's* policy for the other person: how x's own
room treats them ("always" admit, "ask" prompt the host, "never" deny). Default "ask".
"""
from __future__ import annotations

import secrets

from .store import JsonStore

POLICIES = ("always", "ask", "never")
INVITE_TTL_MS = 24 * 3600 * 1000
INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
INVITE_LEN = 8
MAX_ACTIVE_INVITES = 10


class FriendError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _key(a: str, b: str) -> str:
    return "|".join(sorted((a, b)))


class Friends:
    def __init__(self, store: JsonStore, clock):
        self.store, self.clock = store, clock

    # ---- invites -----------------------------------------------------------
    def _purge_invites(self, now: int) -> None:
        inv = self.store.data["invites"]
        for code in [c for c, i in inv.items() if i["expiresAt"] <= now]:
            del inv[code]

    def invite(self, uid: str) -> tuple[str, int]:
        now = self.clock()
        with self.store.lock:
            self._purge_invites(now)
            inv = self.store.data["invites"]
            if sum(1 for i in inv.values() if i["inviter"] == uid) >= MAX_ACTIVE_INVITES:
                raise FriendError(429, "too many active invites")
            while True:
                code = "".join(secrets.choice(INVITE_ALPHABET) for _ in range(INVITE_LEN))
                if code not in inv:
                    break
            inv[code] = {"inviter": uid, "expiresAt": now + INVITE_TTL_MS}
            self.store.save()
            return code, now + INVITE_TTL_MS

    def accept(self, uid: str, code: str) -> str:
        """Consume `code`; returns the inviter's userId. Unknown/expired/used -> 404."""
        now = self.clock()
        with self.store.lock:
            self._purge_invites(now)
            inv = self.store.data["invites"]
            i = inv.get((code or "").strip().upper())
            if i is None:
                raise FriendError(404, "unknown or expired code")
            if i["inviter"] == uid:
                raise FriendError(400, "cannot accept your own invite")  # code stays valid
            del inv[(code or "").strip().upper()]
            k = _key(uid, i["inviter"])
            self.store.data["edges"].setdefault(
                k, {"since": now, "policy": {uid: "ask", i["inviter"]: "ask"}})
            self.store.save()
            return i["inviter"]

    # ---- edges -------------------------------------------------------------
    def friends_of(self, uid: str) -> list[str]:
        out = []
        for k in self.store.data["edges"]:
            a, b = k.split("|")
            if uid in (a, b):
                out.append(b if a == uid else a)
        return out

    def is_friend(self, a: str, b: str) -> bool:
        return _key(a, b) in self.store.data["edges"]

    def policy(self, owner: str, other: str) -> str | None:
        """`owner`'s policy for `other`, or None when they are not friends."""
        e = self.store.data["edges"].get(_key(owner, other))
        return e["policy"].get(owner, "ask") if e else None

    def set_policy(self, owner: str, other: str, policy: str) -> None:
        if policy not in POLICIES:
            raise FriendError(422, "bad policy")
        with self.store.lock:
            e = self.store.data["edges"].get(_key(owner, other))
            if e is None:
                raise FriendError(404, "not a friend")
            e["policy"][owner] = policy
            self.store.save()

    def remove(self, a: str, b: str) -> bool:
        with self.store.lock:
            gone = self.store.data["edges"].pop(_key(a, b), None) is not None
            if gone:
                self.store.save()
            return gone
