"""Room-driven control of the bot: bot.start / bot.stop / bot.volume / bot.mute -> bot.state.

No Discord imports: the voice side is an injected object, so this is unit-tested with a fake.

    voice.connected          -> bool      in a voice channel right now
    await voice.join(channel=None) -> bool  join `channel`, else CHANNEL_ID, else stay where it is; False if impossible
    await voice.leave()

A command can never crash the process: failures are logged and `bot.state` is sent regardless.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from .branding import LOG_TAG
from .follower import Follower

log = logging.getLogger(f"{LOG_TAG}.control")


class BotController:
    def __init__(self, follower: Follower, voice, send: Callable[[dict], Awaitable[None]]):
        self.follower, self.voice, self._send = follower, voice, send
        self.following = False

    def state(self) -> dict:
        return {"type": "bot.state", "connected": bool(self.voice.connected), "following": self.following,
                "volume": int(self.follower.volume), "muted": bool(self.follower.muted)}

    async def report(self) -> None:
        try:
            await self._send(self.state())
        except Exception as e:  # socket gone: the next connect reports again
            log.warning("could not send bot.state: %s", type(e).__name__)

    # ---- actions (also used by the /music slash commands) -----------------------------------------
    async def start(self, channel=None) -> bool:
        if not await self.voice.join(channel):
            log.warning("bot.start: no voice channel to join (set CHANNEL_ID or join one first)")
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
        try:
            if t == "bot.start":
                await self.start()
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
