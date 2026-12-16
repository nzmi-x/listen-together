"""Remote control of the bot: bot.start {room, channelId} / bot.stop / bot.volume / bot.mute -> bot.state.

The controller owns what the bot is doing: which room it follows, which voice channel it is in, volume and mute.
It has no Discord or websocket imports; everything outside is injected, so it is unit-tested with fakes.

    voice.connected / voice.channel -> (id, name) / voice.list_channels() / await voice.join(ch) / await voice.leave()
    voice.reconnecting               True while the library holds a voice client that is (re)connecting
    voice.keep_audio()               make sure the one audio player runs (silence while idle) if connected
    await attach(room) -> Follower   open the in-room renderer session for `room` (receives the timeline)
    await detach()                   close it
    on_channel(id | None)            optional: the channel the bot is meant to sit in changed (persist it)
    await send(msg)                  write to the lobby socket

Voice lifetime: the bot stays in its voice channel. Only an explicit command leaves or moves it (`leave()`,
`bot.start` with another channel, /music join). stop() and room_gone() only stop following the room.

Drops: discord.py reconnects a dropped voice connection by itself (close 1006 -> "Reconnecting in ~1 s"). Our
watcher never races it: it waits REJOIN_GRACE_S, keeps waiting while the library is still reconnecting, and only
if the voice client is then gone entirely does it try ONE join of the same channel.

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
JOIN_TIMEOUT_S = 15  # voice connect/move waits unbounded in discord.py; never wedge the controller lock
ATTACH_TIMEOUT_S = 15  # detach+attach to a room, likewise bounded
REJOIN_GRACE_S = 3.0  # let discord.py's own voice reconnect finish before we look (it usually lands in ~3s)


class VoiceBusy(Exception):
    """voice.join found the library already (re)connecting: it is handling it, this is not a failure."""


class BotController:
    def __init__(self, voice, send: Callable[[dict], Awaitable[None]],
                 attach: Callable[[str], Awaitable[Follower]], detach: Callable[[], Awaitable[None]], *,
                 volume: int = DEFAULT_VOLUME, muted: bool = False,
                 on_channel: Callable[[str | None], None] | None = None,
                 rejoin_grace: float = REJOIN_GRACE_S, sleep=asyncio.sleep):
        self.voice, self._send, self._attach, self._detach = voice, send, attach, detach
        self.volume, self.muted = volume, muted
        self.follower: Follower | None = None
        self.room: str | None = None
        self.following = False
        self.target: str | None = None  # the channel we are meant to be in; None after an explicit leave
        self._on_channel, self._rejoin_grace, self._sleep = on_channel, rejoin_grace, sleep
        self._rejoin_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()  # one start/stop at a time (slash commands and the room can race)
        self.last_error: tuple[str, str] | None = None  # newest _error, for the HTTP control API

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
        self.last_error = (code, message)
        log.warning("%s: %s", code, message)
        await self._say({"type": "error", "code": code, "message": message, **({"room": room} if room else {})})

    # ---- actions (also used by the /music slash commands) -----------------------------------------------
    async def unplayable(self, key: str, room: str | None = None) -> None:
        """The follower gave up on `key` after its retry budget: tell the host once."""
        await self._error("unplayable", f"cannot resolve {key}"[:256], room or self.room)

    def _set_target(self, channel_id: str | None) -> None:
        if channel_id == self.target:
            return
        self.target = channel_id
        if self._on_channel is not None:
            try:
                self._on_channel(channel_id)
            except Exception:
                log.warning("could not remember the voice channel", exc_info=True)

    def _joined(self) -> None:
        """Remember where voice actually is, so a drop rejoins exactly there."""
        cid = self.voice.channel[0] if self.voice.connected else None
        if cid:
            self._set_target(cid)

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
            try:
                joined = await asyncio.wait_for(self.voice.join(channel), timeout=JOIN_TIMEOUT_S)
            except TimeoutError:
                await self._error("voice_timeout", "voice connection timed out; try again", room)
                return False
            except VoiceBusy:
                await self._error("no_channel", "voice is reconnecting; try again in a moment", room)
                return False
            if not joined:
                await self._error("no_channel", "no voice channel to join: pick one or set CHANNEL_ID", room)
                await self._close_room()
                return False
            self._joined()
            if self.follower is None:
                try:
                    self.follower = await asyncio.wait_for(self._attach(room), timeout=ATTACH_TIMEOUT_S)
                except TimeoutError:
                    await self._error("attach_timeout", "attaching to the room timed out; try again", room)
                    return False
            self.follower.volume, self.follower.muted = self.volume, self.muted
            await self.follower.set_active(True)
            self.room, self.following = room, True
            self.last_error = None
            log.info("following room=%s", room)
            return True

    async def stop(self) -> bool:
        """Stop following the room (close its session). Voice, volume and mute are untouched.
        Returns whether it was following."""
        async with self._lock:
            was = self.following or self.room is not None
            await self._close_room()
            log.info("stopped following; staying in voice; lobby socket kept")
            return was

    async def silence(self) -> bool:
        """A Together host's botcmd stop: stop producing audio but keep the room session attached (so a later botcmd
        start, which arrives over that same session, can resume) and stay in voice. Returns whether it was following."""
        async with self._lock:
            was = self.following
            if self.follower is not None:
                await self.follower.set_active(False)
            self.following = False
            log.info("silenced; room session kept; staying in voice")
            return was

    async def leave(self) -> bool:
        """Explicit command only (/music leave): stop following AND leave voice, and forget the channel so nothing
        rejoins it. Returns whether it was following or in voice."""
        async with self._lock:
            was = self.following or self.room is not None or bool(self.voice.connected)
            self._cancel_rejoin()
            self._set_target(None)
            await self._close_room()
            await self.voice.leave()
            log.info("left voice on command")
            return was

    async def room_gone(self, code: str | None = None) -> None:
        """The room we follow no longer exists: stop following it, stay in voice.
        Bound to a session's room code: a stale session's on_gone is ignored once the controller follows another room."""
        if code is not None and self.room not in (None, code):
            log.info("ignoring room_gone for %s: following %s", code, self.room)
            return
        await self.stop()
        await self.report()

    # ---- staying in voice ------------------------------------------------------------------------------------
    async def startup(self, configured: str | None, remembered: str | None) -> str | None:
        """On ready: join CHANNEL_ID if set, else the channel we were in before the restart, if still joinable,
        else nothing (one log line). One attempt, no retry loop. Returns the channel id joined."""
        async with self._lock:
            if self.voice.connected:
                self._joined()
                return self.target
            try:
                known = {c["id"]: c for c in self.voice.list_channels()}
            except Exception:
                log.exception("startup: listing voice channels failed")
                known = {}
            for source, cid in (("CHANNEL_ID", configured), ("previous channel", remembered)):
                if not cid:
                    continue
                cid = str(cid)
                ch = known.get(cid)
                if ch is None or not ch["joinable"]:
                    log.warning("startup: %s %s is missing or not joinable", source, cid)
                    if source == "CHANNEL_ID":
                        return None  # configured but unusable: do not guess another channel
                    continue
                try:
                    ok = await self.voice.join(cid)
                except Exception:
                    log.exception("startup: joining %s failed", cid)
                    return None
                if ok:
                    self._joined()
                    log.info("startup: joined %s (%s)", cid, source)
                    return cid
                log.warning("startup: could not join %s", cid)
                return None
            log.info("startup: no channel to join (no CHANNEL_ID, no joinable previous channel)")
            return None

    def voice_dropped(self) -> None:
        """Discord dropped our voice connection. If we are meant to be somewhere, rejoin that channel."""
        if self.target is None or (self._rejoin_task is not None and not self._rejoin_task.done()):
            return
        self._rejoin_task = asyncio.ensure_future(self._rejoin(self.target))

    def _cancel_rejoin(self) -> None:
        t, self._rejoin_task = self._rejoin_task, None
        if t is not None and not t.done() and t is not asyncio.current_task():
            t.cancel()

    async def _rejoin(self, cid: str) -> bool:
        """After a drop: poll at grace cadence until discord.py reconnects us or we rejoin
        ourselves, a few attempts of our own included. Bounded rounds: a dead gateway must
        not spin this forever (the next drop/start re-arms it)."""
        for attempt in range(6):
            await self._sleep(self._rejoin_grace)
            while self.target == cid and not self.voice.connected and self.voice.reconnecting:
                await self._sleep(self._rejoin_grace)
            if self.target != cid:  # an explicit leave/move happened meanwhile
                return False
            if self.voice.connected:
                self.voice.keep_audio()  # the player gives up if a reconnect outlasts its own wait: restart it
                log.info("voice back in channel=%s (discord.py reconnected)", cid)
                await self.report()
                return True
            try:
                async with self._lock:
                    if self.target != cid or self.voice.connected:
                        return self.voice.connected
                    ok = await self.voice.join(cid)
            except VoiceBusy:
                continue  # the library took over again: loop and watch for its reconnect
            except Exception as e:
                log.warning("rejoin %s failed: %s; retrying", cid, type(e).__name__)
                ok = False
            if ok:
                log.info("rejoined voice channel=%s", cid)
                await self.report()
                return True
            log.warning("rejoin %s attempt %d failed; retrying", cid, attempt + 1)
        log.warning("rejoin %s: giving up after retries; staying out until told to join", cid)
        await self.report()
        return False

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
