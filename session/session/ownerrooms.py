"""Every user has one permanent room, addressed by its owner: {uid: {"code", "policy", "invites": [uid, ...]}}.

The code is an internal address (clients never need it). `policy` is the room's visibility and default entry rule:
"public" (anyone walks in), "ask" (knock; the default) or "private" (invited users only). Invites persist in the
user store, so they survive a restart; the live Room object itself is recreated on demand under the same code.
"""
from __future__ import annotations

from collections.abc import Callable

from .store import JsonStore

ROOM_POLICIES = ("public", "ask", "private")
DEFAULT_POLICY = "ask"
MAX_INVITES = 200


class OwnerRooms:
    def __init__(self, store: JsonStore):
        self.store = store
        self._rooms: dict[str, dict] = store.data.setdefault("rooms", {})

    def by_code(self) -> dict[str, str]:
        return {r["code"]: uid for uid, r in self._rooms.items() if r.get("code")}

    def get(self, uid: str) -> dict | None:
        return self._rooms.get(uid)

    def ensure(self, uid: str, new_code: Callable[[], str]) -> dict:
        """The user's room record, created (once) on first use."""
        with self.store.lock:
            rec = self._rooms.get(uid)
            if rec is None:
                rec = self._rooms[uid] = {"code": new_code(), "policy": DEFAULT_POLICY, "invites": []}
                self.store.save()
            return rec

    def policy(self, uid: str) -> str:
        rec = self._rooms.get(uid)
        return rec["policy"] if rec and rec.get("policy") in ROOM_POLICIES else DEFAULT_POLICY

    def set_policy(self, uid: str, policy: str, new_code: Callable[[], str]) -> dict:
        rec = self.ensure(uid, new_code)
        with self.store.lock:
            if rec["policy"] != policy:
                rec["policy"] = policy
                self.store.save()
        return rec

    def invites(self, uid: str) -> list[str]:
        rec = self._rooms.get(uid)
        return list(rec["invites"]) if rec else []

    def is_invited(self, owner: str, user: str | None) -> bool:
        rec = self._rooms.get(owner)
        return bool(user and rec and user in rec["invites"])

    def invite(self, owner: str, user: str, new_code: Callable[[], str]) -> bool:
        """False when the invite list is full."""
        rec = self.ensure(owner, new_code)
        with self.store.lock:
            if user not in rec["invites"]:
                if len(rec["invites"]) >= MAX_INVITES:
                    return False
                rec["invites"].append(user)
                self.store.save()
        return True

    def uninvite(self, owner: str, user: str) -> None:
        with self.store.lock:
            rec = self._rooms.get(owner)
            if rec and user in rec["invites"]:
                rec["invites"].remove(user)
                self.store.save()
