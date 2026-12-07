"""One INFO line per /audio request (and one when the client drops mid-body), without touching the response.

A pure-ASGI wrapper: it watches `send` (status, headers, body bytes) and the request headers, nothing else, so the
endpoint behaves exactly as before. No bodies and no token are logged: only the track key.
"""
from __future__ import annotations

import logging
import re
import time
import uuid

log = logging.getLogger("origin.audio")
_PATH = re.compile(r"^/addon/[^/]+/audio/(?P<key>.+)$")


def _h(headers: list, name: bytes) -> str:
    for k, v in headers:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


def _total(content_range: str, content_length: str) -> str:
    m = re.search(r"/(\d+|\*)$", content_range)
    return m.group(1) if m else (content_length or "?")


class AudioLog:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        m = _PATH.match(scope.get("path", "")) if scope["type"] == "http" else None
        if not m:
            return await self.app(scope, receive, send)
        req = scope.get("headers") or []
        rid = (_h(req, b"x-request-id") or uuid.uuid4().hex)[:12]
        key, rng, ua = m["key"][:60], _h(req, b"range") or "-", _h(req, b"user-agent")[:60] or "-"
        t0 = time.monotonic()
        st = {"status": 0, "bytes": 0, "length": None, "cache": "-", "total": "?"}
        disconnected = False

        async def spy_receive():
            nonlocal disconnected
            msg = await receive()
            if msg["type"] == "http.disconnect":
                disconnected = True
            return msg

        async def spy_send(message):
            if message["type"] == "http.response.start":
                h = message.get("headers") or []
                st["status"] = message["status"]
                cl = _h(h, b"content-length")
                st["length"] = int(cl) if cl.isdigit() else None
                st["cache"] = _h(h, b"x-cache") or "-"
                st["total"] = _total(_h(h, b"content-range"), cl)
            elif message["type"] == "http.response.body":
                st["bytes"] += len(message.get("body") or b"")
            await send(message)

        outcome = "ok"
        try:
            await self.app(scope, spy_receive, spy_send)
        except BaseException as e:  # cancelled / send failed because the peer went away
            outcome = type(e).__name__
            raise
        finally:
            head = scope.get("method") == "HEAD"
            short = st["length"] is not None and st["bytes"] < st["length"] and not head
            log.info("audio rid=%s %s key=%s range=%s ua=%s -> %s cache=%s sent=%d len=%s total=%s ms=%d",
                     rid, scope.get("method"), key, rng, ua, st["status"], st["cache"], st["bytes"],
                     st["length"] if st["length"] is not None else "?", st["total"],
                     (time.monotonic() - t0) * 1000)
            if short or (disconnected and st["status"] and not head and st["bytes"] != st["length"]) or outcome != "ok":
                log.info("audio DROPPED rid=%s key=%s range=%s sent=%d of %s (%s)", rid, key, rng, st["bytes"],
                         st["length"] if st["length"] is not None else "?",
                         "client disconnected" if disconnected or short else outcome)
