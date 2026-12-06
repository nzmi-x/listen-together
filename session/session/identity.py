"""Stable identities: POST /identity issues a userId and a per-device token.

Only a SHA-256 of the device token is stored; the plaintext exists on the device.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid

from .store import JsonStore

LASTSEEN_WRITE_EVERY_MS = 60_000


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Identity:
    def __init__(self, store: JsonStore, clock):
        self.store, self.clock = store, clock
        self._by_hash: dict[str, str] = {u["tokenHash"]: uid for uid, u in store.data["users"].items()}

    def create(self, name: str) -> tuple[dict, str]:
        token = secrets.token_hex(16)  # 32 hex chars
        uid = str(uuid.uuid4())
        now = self.clock()
        with self.store.lock:
            self.store.data["users"][uid] = {"name": name, "tokenHash": _h(token), "createdAt": now, "lastSeen": now}
            self._by_hash[_h(token)] = uid
            self.store.save()
        return {"userId": uid, "name": name}, token

    def authenticate(self, token: str | None) -> str | None:
        if not token or len(token) > 128:
            return None
        return self._by_hash.get(_h(token))

    def get(self, uid: str) -> dict | None:
        u = self.store.data["users"].get(uid)
        return {"userId": uid, "name": u["name"]} if u else None

    def rename(self, uid: str, name: str) -> None:
        with self.store.lock:
            u = self.store.data["users"][uid]
            if u["name"] != name:
                u["name"] = name
                self.store.save()

    def touch(self, uid: str) -> None:
        """Update lastSeen in memory; persist at most once a minute per user."""
        now = self.clock()
        with self.store.lock:
            u = self.store.data["users"].get(uid)
            if u and now - u["lastSeen"] >= LASTSEEN_WRITE_EVERY_MS:
                u["lastSeen"] = now
                self.store.save()
