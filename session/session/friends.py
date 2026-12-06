"""Per-person join policy, plus the legacy invite codes and friendship edges.

Private-server model: every registered identity is everyone's friend. There is nothing to accept and no
pending state; `policies[owner][other]` is how *owner's* room treats `other` ("always" admit, "ask" prompt the
host, "never" deny), default "ask". The invite endpoints still create edges but an edge gates nothing.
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
        self._migrate()

    def _migrate(self) -> None:
        """Policies used to live inside the friendship edge; move them to the per-person table (once)."""
        pol, changed = self.store.data["policies"], False
        for k, e in self.store.data["edges"].items():
            a, b = k.split("|")
            for owner, other in ((a, b), (b, a)):
                v = (e.get("policy") or {}).get(owner)
                if v in POLICIES and v != "ask" and other not in pol.get(owner, {}):
                    pol.setdefault(owner, {})[other] = v
                    changed = True
            if e.get("policy"):
                e["policy"], changed = {}, True
        if changed:
            self.store.save()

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
            self.store.data["edges"].setdefault(k, {"since": now, "policy": {}})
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

    def policy(self, owner: str, other: str) -> str:
        """`owner`'s policy for `other`: always | ask | never. Anyone not set otherwise is "ask"."""
        return self.store.data["policies"].get(owner, {}).get(other, "ask")

    def set_policy(self, owner: str, other: str, policy: str) -> None:
        if policy not in POLICIES:
            raise FriendError(422, "bad policy")
        with self.store.lock:
            if other == owner or other not in self.store.data["users"]:
                raise FriendError(404, "unknown user")
            mine = self.store.data["policies"].setdefault(owner, {})
            if policy == "ask":  # the default needs no row
                mine.pop(other, None)
            else:
                mine[other] = policy
            if not mine:
                self.store.data["policies"].pop(owner, None)
            self.store.save()

    def remove(self, a: str, b: str) -> bool:
        """Forget `a`'s policy for `b` (they fall back to "ask") and any legacy friendship edge between them.
        `b`'s own policy for `a` is b's business and stays."""
        with self.store.lock:
            had_policy = self.store.data["policies"].get(a, {}).pop(b, None) is not None
            if not self.store.data["policies"].get(a, True):
                self.store.data["policies"].pop(a, None)
            had_edge = self.store.data["edges"].pop(_key(a, b), None) is not None
            if had_policy or had_edge:
                self.store.save()
            return had_policy or had_edge
