"""Discord front end: /music join|leave|now|volume. Everything else lives in follower/session."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

import discord
import httpx
import websockets
from discord import app_commands

from .audio import RoomAudio
from .branding import APP_NAME, LOG_TAG
from .config import Config
from .control import BotController, VoiceBusy
from .follower import DEFAULT_VOLUME, Follower
from .httpctl import ControlServer, make_app
from .pipe import FFmpegPipe
from .session import LobbyLink, RoomSession, lobby_url, make_resolver, new_client_id, ws_url
from .together import TogetherSession

log = logging.getLogger(f"{LOG_TAG}.bot")
CODE_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
PLAYER_RESTART_S = 1.0  # a stopped audio player is re-checked after this, so a crash cannot spin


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
            ok = await self.bot.controller.start(room, channel)
            await self.bot.controller.report()
            if not ok:
                return await i.followup.send("Couldn't join. Check the journal.", ephemeral=True)
        except Exception:
            log.exception("join failed room=%s", room)
            return await i.followup.send("Couldn't join. Check the journal.", ephemeral=True)
        await i.followup.send(f"Following room **{room}** in {channel.mention}.", ephemeral=True)

    @app_commands.command(name="leave", description="Leave the voice channel")
    async def leave(self, i: discord.Interaction):
        if (err := self._guard(i)):
            return await i.response.send_message(err, ephemeral=True)
        was = await self.bot.controller.leave()
        await self.bot.controller.report()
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
        self.bot.controller.set_volume(percent)
        await self.bot.controller.report()
        log.info("volume set to %d%%", percent)
        await i.response.send_message(f"Volume {percent}%.", ephemeral=True)


def describe_channels(guild, me) -> list[dict]:
    """The guild's voice and stage channels as the app sees them. Only plain voice channels can be `joinable`
    (the bot cannot speak on a stage without being invited), and only with View Channel + Connect + Speak."""
    out = []
    for ch in sorted([*guild.voice_channels, *guild.stage_channels], key=lambda c: (c.position, c.id)):
        perms = ch.permissions_for(me)
        ok = isinstance(ch, discord.VoiceChannel) and bool(perms.view_channel and perms.connect and perms.speak)
        out.append({"id": str(ch.id), "name": ch.name, "members": len(ch.members), "joinable": ok})
    return out


class DiscordVoice:
    """The voice side of BotController, backed by discord.py."""

    def __init__(self, bot: "DJBot"):
        self.bot = bot

    def _guild(self):
        return self.bot.get_guild(self.bot.cfg.guild_id)

    @property
    def connected(self) -> bool:
        g = self._guild()
        return bool(g and g.voice_client is not None and g.voice_client.is_connected())

    @property
    def channel(self):
        g = self._guild()
        ch = g.voice_client.channel if g and g.voice_client is not None else None
        return (str(ch.id), ch.name) if ch is not None else (None, None)

    def list_channels(self) -> list[dict]:
        g = self._guild()
        return describe_channels(g, g.me) if g is not None else []

    async def join(self, channel=None) -> bool:
        g = self._guild()
        if g is None:
            return False
        vc = g.voice_client
        if isinstance(channel, str):
            channel = g.get_channel(int(channel)) if channel.isdigit() else None
        if channel is None and self.bot.cfg.channel_id:
            channel = g.get_channel(self.bot.cfg.channel_id)
        if channel is None and vc is not None:
            channel = vc.channel  # stay where we are
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return False
        try:
            if vc is None:
                vc = await channel.connect(self_deaf=True)
            elif not vc.is_connected():
                # discord.py is mid (re)connect. Never stop/replay over it: the running player resumes by itself.
                if vc.channel is not None and vc.channel.id == channel.id:
                    return True
                raise VoiceBusy(f"reconnecting to {getattr(vc.channel, 'id', None)}")
            elif vc.channel.id != channel.id:
                await vc.move_to(channel)
        except discord.ClientException as e:  # "Already connected" / "Not connected": the library owns it
            raise VoiceBusy(str(e)) from e
        self.keep_audio()
        log.info("in voice channel=%s", channel.id)
        return True

    @property
    def reconnecting(self) -> bool:
        """discord.py keeps the VoiceClient while it reconnects; it is removed only once it gives up or we leave."""
        g = self._guild()
        return bool(g and g.voice_client is not None and not g.voice_client.is_connected())

    def keep_audio(self) -> bool:
        """Run the ONE audio player while voice is connected. RoomAudio sends silence while idle (keeps RTP flowing
        and the UDP path warm) and the room's frames the moment a track is aligned: no player restart per track.
        Never stops a running player. Returns whether it started one."""
        g = self._guild()
        vc = g.voice_client if g is not None else None
        if vc is None or not vc.is_connected() or vc.is_playing() or vc.is_paused():
            return False
        loop = asyncio.get_running_loop()

        def ended(err):  # player thread: leave/disconnect, an aborted reconnect wait, or a crash
            if err:
                log.warning("voice player stopped: %s", err)
            if not self.bot.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.call_later, PLAYER_RESTART_S, self.keep_audio)
                except RuntimeError:  # loop already closed
                    pass
        try:
            vc.play(RoomAudio(self.bot), after=ended)
        except discord.ClientException as e:
            log.info("audio player not started: %s", e)
            return False
        log.info("voice audio running (silence until a track plays)")
        return True

    async def leave(self) -> None:
        g = self._guild()
        if g is not None and g.voice_client is not None:
            await g.voice_client.disconnect()


async def run_botcmd(controller, code: str, frame: dict) -> None:
    """Carry out a Together host's bot command (relayed by the server as a botcmd frame). Never raises."""
    action = frame.get("botAction")
    if getattr(controller, "room", None) not in (None, code):
        log.warning("botcmd ignored: controller is on another room")
        return
    try:
        if action == "start":
            log.info("botcmd start")
            await controller.start(code, None)  # None: the configured CHANNEL_ID, the owner's general channel
        elif action == "stop":
            log.info("botcmd stop")
            await controller.silence()  # audio only: the party session stays attached so start can resume; voice stays
        elif action == "volume":
            percent = frame.get("percent")
            if isinstance(percent, bool) or not isinstance(percent, int):
                log.warning("botcmd volume ignored: no integer percent")
                return
            log.info("botcmd volume percent=%d", percent)
            controller.set_volume(percent)
        elif action == "mute":
            muted = frame.get("muted")
            if not isinstance(muted, bool):
                log.warning("botcmd mute ignored: no boolean muted")
                return
            log.info("botcmd mute muted=%s", muted)
            controller.set_muted(muted)
        else:
            log.warning("botcmd ignored: unknown botAction")
    except Exception:  # a command must never take the session down
        log.exception("botcmd %s failed", action if isinstance(action, str) else "?")


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "naz-music" / "channel"


def load_channel(path: Path) -> str | None:
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    return raw if raw.isdigit() else None


def save_channel(path: Path, channel_id: str | None) -> None:
    if channel_id is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(channel_id)


class DJBot(discord.Client):
    def __init__(self, cfg: Config):
        super().__init__(intents=discord.Intents.default())  # no privileged intents needed
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.http_client = httpx.AsyncClient(timeout=15, follow_redirects=True)
        self.resolver_client = httpx.AsyncClient(timeout=60, follow_redirects=True)  # origin resolves may take >15s (REV-C #8)
        self.session: RoomSession | TogetherSession | None = None   # the in-room socket of the room being followed
        self.together_tokens: dict = {}           # Together membership tokens, in memory only (never logged)
        self.follower: Follower | None = None
        self._startup_done = False
        self._closing = False
        self.lobby: LobbyLink | None = None       # the process-wide command socket (needs BOT_KEY)
        self.state_file = state_path()
        self.remembered_channel = load_channel(self.state_file)  # where we were before this start
        self.controller = BotController(DiscordVoice(self), self._to_lobby, self.attach_room, self.detach_room,
                                        volume=DEFAULT_VOLUME,
                                        on_channel=lambda cid: save_channel(self.state_file, cid))
        self.control_http: ControlServer | None = None  # loopback control API (BOT_HTTP_PORT), started once

    async def _to_lobby(self, msg: dict) -> None:
        if self.lobby is not None:
            await self.lobby.send(msg)

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.cfg.guild_id)
        self.tree.add_command(MusicGroup(self), guild=guild)
        await self.tree.sync(guild=guild)
        await self.start_control_http()

    async def start_control_http(self) -> None:
        """Bind the loopback control API once (setup_hook runs once per login; the guard makes it once per process).
        A bind failure is logged and the bot keeps running without it."""
        if not self.cfg.http_port or self.control_http is not None:
            return
        server = ControlServer(make_app(self.controller, self.cfg.control_token, normalize_code), self.cfg.http_port, self.cfg.http_host)
        try:
            await server.start()
        except OSError as e:
            log.error("control API not started: cannot bind %s:%d (%s)", self.cfg.http_host, self.cfg.http_port, type(e).__name__)
            return
        self.control_http = server

    async def on_ready(self) -> None:
        log.info("ready as %s in guild %s", self.user, self.cfg.guild_id)
        if self.cfg.bot_key and self.lobby is None:  # on_ready can fire again after a reconnect: start once
            url = lobby_url(self.cfg.session_base, self.cfg.bot_key, new_client_id())
            self.lobby = LobbyLink(url, websockets.connect, self.controller.handle, self.controller.on_open)
            self.lobby.start()
            log.info("lobby socket starting")
        if not self._startup_done:  # once: on_ready fires again after gateway reconnects
            self._startup_done = True
            cfg_ch = str(self.cfg.channel_id) if self.cfg.channel_id else None
            await self.controller.startup(cfg_ch, self.remembered_channel)
            await self.controller.report()

    async def on_voice_state_update(self, member, before, after) -> None:
        if self._closing or self.user is None or member.id != self.user.id or before.channel is None or after.channel is not None:
            return
        log.warning("voice connection dropped (channel=%s)", before.channel.id)
        self.controller.voice_dropped()

    async def attach_room(self, code: str) -> Follower:
        """Open the in-room session (as the room's renderer when BOT_KEY is set) so the follower gets the timeline."""
        await self.detach_room()
        follower = Follower(make_resolver(self.cfg.origin_base, self.resolver_client),
                            lambda args, start: FFmpegPipe(args, start),
                            lambda: time.time_ns() // 1_000_000, volume=self.controller.volume)
        follower.room_code, follower.muted, follower.active = code, self.controller.muted, False
        follower.on_unplayable = lambda key: self.controller.unplayable(key, code)
        self.follower = follower
        if self.cfg.together_base:
            self.session = TogetherSession(self.cfg.together_base, code, follower, self.http_client,
                                           websockets.connect, on_gone=lambda: self.controller.room_gone(code),
                                           tokens=self.together_tokens,
                                           on_botcmd=lambda frame: run_botcmd(self.controller, code, frame),
                                           bot_secret=self.cfg.together_bot_secret)
            self.session.start()
            log.info("attached to together party=%s", code)
            return follower
        url = ws_url(self.cfg.session_base, code, new_client_id(), bot_key=self.cfg.bot_key)
        self.session = RoomSession(url, follower, websockets.connect, on_gone=lambda: self.controller.room_gone(code))
        self.session.start()
        log.info("attached to room=%s renderer=%s", code, bool(self.cfg.bot_key))
        return follower

    async def detach_room(self) -> None:
        s, self.session, self.follower = self.session, None, None
        if s is not None:
            await s.stop()

    async def close(self) -> None:
        self._closing = True  # our own disconnect on shutdown must not trigger a rejoin
        if self.control_http is not None:
            await self.control_http.stop()
            self.control_http = None
        await self.controller.stop()  # process shutdown: keep the remembered channel for the next start
        if self.lobby is not None:
            await self.lobby.stop()
        await self.http_client.aclose()
        await self.resolver_client.aclose()
        await super().close()
