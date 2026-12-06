"""Room-driven control of the bot: bot.start / bot.stop / bot.volume / bot.mute -> bot.state.

No Discord imports: the voice side is an injected object, so this is unit-tested with a fake.

    voice.connected          -> bool      in a voice channel right now
    voice.channel            -> (id, name) | (None, None)   the channel it is in
    voice.list_channels()    -> [{"id","name","members","joinable"}]   the guild's voice channels
    await voice.join(channel=None) -> bool  join `channel` (an id string from the app, or a channel object from
                                            /music join), else CHANNEL_ID, else stay where it is; False if impossible
    await voice.leave()

A command can never crash the process: failures are logged and `bot.state` is sent regardless.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from .branding import LOG_TAG
from .follower import Follower

log = logging.getLogger(f"{LOG_TAG}.control")
MAX_CHANNELS = 200  # the session service accepts at most this many


class BotController:
    def __init__(self, follower: Follower, voice, send: Callable[[dict], Awaitable[None]]):
        self.follower, self.voice, self._send = follower, voice, send
        self.following = False

    def state(self) -> dict:
        connected = bool(self.voice.connected)
        cid, cname = self.voice.channel if connected else (None, None)
        return {"type": "bot.state", "connected": connected, "following": self.following,
                "volume": int(self.follower.volume), "muted": bool(self.follower.muted),
                "channelId": cid, "channelName": cname}

    def channels(self) -> dict:
        return {"type": "bot.channels", "channels": list(self.voice.list_channels())[:MAX_CHANNELS]}

    async def report_channels(self) -> None:
        try:
            await self._send(self.channels())
        except Exception as e:
            log.warning("could not send bot.channels: %s", type(e).__name__)

    async def on_open(self) -> None:
        """Socket (re)connected: say what we are doing and what we could join."""
        await self.report()
        await self.report_channels()

    async def _error(self, code: str, message: str) -> None:
        log.warning("%s: %s", code, message)
        try:
            await self._send({"type": "error", "code": code, "message": message})
        except Exception as e:
            log.warning("could not send error: %s", type(e).__name__)

    async def report(self) -> None:
        try:
            await self._send(self.state())
        except Exception as e:  # socket gone: the next connect reports again
            log.warning("could not send bot.state: %s", type(e).__name__)

    # ---- actions (also used by the /music slash commands) -----------------------------------------
    async def start(self, channel=None) -> bool:
        """`channel`: an id string (from the app; checked against the channel list first), a channel object
        (from /music join) or None (CHANNEL_ID, else the current channel)."""
        if isinstance(channel, str):
            known = {c["id"]: c for c in self.voice.list_channels()}
            if channel not in known:
                await self._error("bad_channel", "that voice channel does not exist or is not a voice channel")
                return False
            if not known[channel]["joinable"]:
                await self._error("no_permission", f"I need View Channel, Connect and Speak in {known[channel]['name']}")
                return False
        if not await self.voice.join(channel):
            await self._error("no_channel", "no voice channel to join: pick one or set CHANNEL_ID")
            self.following = False
            return False
        await self.follower.set_active(True)
        self.following = True
        log.info("following room=%s", self.follower.room_code)
        return True

    async def stop(self) -> None:
        self.following = False
        await self.follower.set_active(False)
        await self.voice.leave()
        log.info("stopped following; socket kept")

    def set_volume(self, percent: int) -> None:
        self.follower.volume = max(0, min(100, int(percent)))

    def set_muted(self, muted: bool) -> None:
        self.follower.muted = bool(muted)

    # ---- the room's commands ------------------------------------------------------------------------
    async def handle(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "bot.channels.request":  # a query, not a state change: answer with the list only
            await self.report_channels()
            return
        try:
            if t == "bot.start":
                cid = msg.get("channelId")
                if cid is None or isinstance(cid, str):
                    await self.start(cid)
                else:
                    await self._error("bad_channel", "channelId must be a string")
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
                    log.info("muted=%s", self.follower.muted)
            else:
                log.info("ignoring %s", t)
        except Exception:
            log.exception("%s failed", t)
        finally:
            await self.report()
