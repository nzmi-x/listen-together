"""Discord front end: /music join|leave|now|volume. Everything else lives in follower/session."""
from __future__ import annotations

import logging
import re
import time

import discord
import httpx
import websockets
from discord import app_commands

from .audio import RoomAudio
from .branding import APP_NAME, LOG_TAG
from .config import Config
from .follower import DEFAULT_VOLUME, Follower
from .pipe import FFmpegPipe
from .session import RoomSession, make_resolver, new_client_id, ws_url

log = logging.getLogger(f"{LOG_TAG}.bot")
CODE_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")


def normalize_code(raw: str) -> str | None:
    raw = raw.strip()
    return raw.upper() if CODE_RE.fullmatch(raw) else None


class MusicGroup(app_commands.Group):
    def __init__(self, bot: "DJBot"):
        super().__init__(name="music", description=f"{APP_NAME}: follow a Listen Together room")
        self.bot = bot

    def _guard(self, i: discord.Interaction) -> str | None:
        if i.guild is None or i.guild.id != self.bot.cfg.guild_id:
            return "This bot only works in its own server."
        return None

    @app_commands.command(name="join", description="Join your voice channel and follow a room")
    @app_commands.describe(code="Room code from Listen Together")
    async def join(self, i: discord.Interaction, code: str):
        if (err := self._guard(i)):
            return await i.response.send_message(err, ephemeral=True)
        room = normalize_code(code)
        if room is None:
            return await i.response.send_message("That doesn't look like a room code.", ephemeral=True)
        channel = getattr(getattr(i.user, "voice", None), "channel", None)
        if channel is None and self.bot.cfg.channel_id:
            channel = i.guild.get_channel(self.bot.cfg.channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return await i.response.send_message("Join a voice channel first.", ephemeral=True)
        perms = channel.permissions_for(i.guild.me)
        if not (perms.view_channel and perms.connect and perms.speak):
            return await i.response.send_message(f"I need View Channel, Connect and Speak in {channel.mention}.", ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            await self.bot.follow(i.guild, channel, room)
        except Exception:
            log.exception("join failed room=%s", room)
            return await i.followup.send("Couldn't join. Check the journal.", ephemeral=True)
        await i.followup.send(f"Following room **{room}** in {channel.mention}.", ephemeral=True)

    @app_commands.command(name="leave", description="Leave the voice channel")
    async def leave(self, i: discord.Interaction):
        if (err := self._guard(i)):
            return await i.response.send_message(err, ephemeral=True)
        was = await self.bot.unfollow()
        await i.response.send_message("Left." if was else "Not in a room.", ephemeral=True)

    @app_commands.command(name="now", description="What's playing in the room")
    async def now(self, i: discord.Interaction):
        if (err := self._guard(i)):
            return await i.response.send_message(err, ephemeral=True)
        f = self.bot.follower
        await i.response.send_message(f.now_text() if f else "Not in a room.")

    @app_commands.command(name="volume", description="Set the volume (0-100)")
    @app_commands.describe(percent="0-100")
    async def volume(self, i: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
        if (err := self._guard(i)):
            return await i.response.send_message(err, ephemeral=True)
        self.bot.volume = percent
        if self.bot.follower:
            self.bot.follower.volume = percent
        log.info("volume set to %d%%", percent)
        await i.response.send_message(f"Volume {percent}%.", ephemeral=True)


class DJBot(discord.Client):
    def __init__(self, cfg: Config):
        super().__init__(intents=discord.Intents.default())  # no privileged intents needed
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.http_client = httpx.AsyncClient(timeout=15, follow_redirects=True)
        self.session: RoomSession | None = None
        self.follower: Follower | None = None
        self.volume = DEFAULT_VOLUME

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.cfg.guild_id)
        self.tree.add_command(MusicGroup(self), guild=guild)
        await self.tree.sync(guild=guild)

    async def on_ready(self) -> None:
        log.info("ready as %s in guild %s", self.user, self.cfg.guild_id)

    async def follow(self, guild: discord.Guild, channel, code: str) -> None:
        await self.unfollow(disconnect=False)
        vc = guild.voice_client
        if vc is None:
            vc = await channel.connect(self_deaf=True)
        elif vc.channel.id != channel.id:
            await vc.move_to(channel)
        follower = Follower(make_resolver(self.cfg.origin_base, self.http_client),
                            lambda args, start: FFmpegPipe(args, start),
                            lambda: time.time_ns() // 1_000_000, volume=self.volume)
        follower.room_code = code
        url = ws_url(self.cfg.session_base, code, new_client_id())
        self.follower = follower
        self.session = RoomSession(url, follower, websockets.connect, on_gone=self.unfollow)
        self.session.start()
        if vc.is_playing():
            vc.stop()
        vc.play(RoomAudio(follower), after=lambda e: log.warning("voice player stopped: %s", e) if e else None)
        log.info("following room=%s channel=%s", code, channel.id)

    async def unfollow(self, disconnect: bool = True) -> bool:
        s, self.session, self.follower = self.session, None, None
        if s is not None:
            await s.stop()
        for g in self.guilds:
            if disconnect and g.voice_client is not None:
                await g.voice_client.disconnect()
        return s is not None

    async def close(self) -> None:
        await self.unfollow()
        await self.http_client.aclose()
        await super().close()
