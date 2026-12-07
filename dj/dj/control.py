"""Remote control of the bot: bot.start {room, channelId} / bot.stop / bot.volume / bot.mute -> bot.state.

The controller owns what the bot is doing: which room it follows, which voice channel it is in, volume and mute.
It has no Discord or websocket imports; everything outside is injected, so it is unit-tested with fakes.

    voice.connected / voice.channel -> (id, name) / voice.list_channels() / await voice.join(ch) / await voice.leave()
    await attach(room) -> Follower   open the in-room renderer session for `room` (receives the timeline)
    await detach()                   close it
    await send(msg)                  write to the lobby socket

A command can never crash the process: failures are logged and `bot.state` is sent regardless.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from .branding import LOG_TAG
from .follower import DEFAULT_VOLUME, Follower

log = logging.getLogger(f"{LOG_TAG}.control")
MAX_CHANNELS = 200  # the session service accepts at most this many


class BotController:
    def __init__(self, voice, send: Callable[[dict], Awaitable[None]],
                 attach: Callable[[str], Awaitable[Follower]], detach: Callable[[], Awaitable[None]], *,
                 volume: int = DEFAULT_VOLUME, muted: bool = False):
        self.voice, self._send, self._attach, self._detach = voice, send, attach, detach
        self.volume, self.muted = volume, muted
        self.follower: Follower | None = None
        self.room: str | None = None
        self.following = False
        self._lock = asyncio.Lock()  # one start/stop at a time (slash commands and the room can race)

    # ---- what we tell the room -------------------------------------------------------------------------
    def state(self) -> dict:
        connected = bool(self.voice.connected)
        cid, cname = self.voice.channel if connected else (None, None)
        return {"type": "bot.state", "connected": connected, "following": self.following,
                "volume": int(self.volume), "muted": bool(self.muted), "channelId": cid, "channelName": cname,
                "room": self.room if self.following else None}

    def channels(self) -> dict:
        return {"type": "bot.channels", "channels": list(self.voice.list_channels())[:MAX_CHANNELS]}

    async def _say(self, msg: dict) -> None:
        try:
            await self._send(msg)
        except Exception as e:  # socket gone: the next connect reports again
            log.warning("could not send %s: %s", msg.get("type"), type(e).__name__)

    async def report(self) -> None:
        await self._say(self.state())

    async def report_channels(self) -> None:
        try:
            msg = self.channels()
        except Exception:
            log.exception("listing voice channels failed")
            return
        await self._say(msg)

    async def on_open(self) -> None:
        """The lobby socket (re)connected: say what we are doing and what we could join."""
        await self.report()
        await self.report_channels()

    async def _error(self, code: str, message: str, room: str | None = None) -> None:
        log.warning("%s: %s", code, message)
        await self._say({"type": "error", "code": code, "message": message, **({"room": room} if room else {})})

    # ---- actions (also used by the /music slash commands) -----------------------------------------------
    async def unplayable(self, key: str, room: str | None = None) -> None:
        """The follower gave up on `key` after its retry budget: tell the host once."""
        await self._error("unplayable", f"cannot resolve {key}"[:256], room or self.room)

    async def _close_room(self) -> None:
        f, self.follower, self.room, self.following = self.follower, None, None, False
        if f is not None:
            await f.set_active(False)
        await self._detach()

    async def start(self, room: str | None = None, channel=None) -> bool:
        """Follow `room` (default: the current one) in `channel`: an id string from the app (checked against the
        channel list first), a channel object (from /music join) or None (CHANNEL_ID, else where it is).
        Following another room switches: that room's session is closed first."""
        async with self._lock:
            room = room or self.room
            if room is None:
                await self._error("no_room", "no room to follow")
                return False
            if isinstance(channel, str):
                known = {c["id"]: c for c in self.voice.list_channels()}
                if channel not in known:
                    await self._error("bad_channel", "that voice channel does not exist or is not a voice channel", room)
                    return False
                if not known[channel]["joinable"]:
                    await self._error("no_permission",
                                      f"I need View Channel, Connect and Speak in {known[channel]['name']}", room)
                    return False
            if self.room not in (None, room):
                log.info("switching from room=%s to room=%s", self.room, room)
                await self._close_room()
            if not await self.voice.join(channel):
                await self._error("no_channel", "no voice channel to join: pick one or set CHANNEL_ID", room)
                await self._close_room()
                return False
            if self.follower is None:
                self.follower = await self._attach(room)
            self.follower.volume, self.follower.muted = self.volume, self.muted
            await self.follower.set_active(True)
            self.room, self.following = room, True
            log.info("following room=%s", room)
            return True

    async def stop(self) -> bool:
        """Leave voice and close the room session. Returns whether it was following."""
        async with self._lock:
            was = self.following or self.room is not None
            await self._close_room()
            await self.voice.leave()
            log.info("stopped; lobby socket kept")
            return was

    async def room_gone(self) -> None:
        """The room we follow no longer exists."""
        await self.stop()
        await self.report()

    def set_volume(self, percent: int) -> None:
        self.volume = max(0, min(100, int(percent)))
        if self.follower is not None:
            self.follower.volume = self.volume

    def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)
        if self.follower is not None:
            self.follower.muted = self.muted

    # ---- the room's commands -------------------------------------------------------------------------------
    async def handle(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "bot.channels.request":  # a query, not a state change: answer with the list only
            await self.report_channels()
            return
        try:
            if t == "bot.start":
                room, cid = msg.get("room"), msg.get("channelId")
                if (room is not None and not isinstance(room, str)) or (cid is not None and not isinstance(cid, str)):
                    await self._error("bad_channel", "room and channelId must be strings",
                                      room if isinstance(room, str) else None)
                else:
                    await self.start(room.upper() if room else None, cid)
            elif t == "bot.stop":
                await self.stop()
            elif t == "bot.volume":
                pct = msg.get("percent")
                if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
                    log.warning("bot.volume ignored: percent must be an integer 0-100, got %r", pct)
                else:
                    self.set_volume(pct)
                    log.info("volume set to %d%%", pct)
            elif t == "bot.mute":
                if not isinstance(msg.get("muted"), bool):
                    log.warning("bot.mute ignored: muted must be a boolean")
                else:
                    self.set_muted(msg["muted"])
                    log.info("muted=%s", self.muted)
            else:
                log.info("ignoring %s", t)
        except Exception:
            log.exception("%s failed", t)
        finally:
            await self.report()
