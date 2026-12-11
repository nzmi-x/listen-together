"""The idle keep-alive: DiscordVoice runs ONE RoomAudio player while connected; it is silent while idle and carries
the room's frames while a track plays. Fake guild / voice client / channel objects, no Discord network."""
import asyncio

import discord
import pytest

from dj import bot as botmod
from dj.audio import SILENCE, RoomAudio
from dj.control import VoiceBusy
from dj.ffmpeg import FRAME_BYTES
from dj.timeline import apply_gain
from tests.conftest import T1, Rig

FRAME = bytes([0x00, 0x40]) * (FRAME_BYTES // 2)        # constant s16le sample 16384


class FakePlayer:
    def __init__(self, source, after):
        self.source, self.after, self.running = source, after, True

    def stop(self, error=None):                          # what discord.py's AudioPlayer does when its thread ends
        if self.running:
            self.running = False
            self.after(error)


class FakeVC:
    """Mirrors the VoiceClient rules that matter: play() raises ClientException when not connected or already
    playing; disconnect() stops the player and removes the client from the guild."""

    def __init__(self, guild, channel):
        self.guild, self.channel = guild, channel
        self.connected = True
        self.players: list[FakePlayer] = []
        self.stops = 0
        self.moves: list = []

    @property
    def player(self):
        return self.players[-1] if self.players else None

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.player is not None and self.player.running

    def is_paused(self):
        return False

    def play(self, source, *, after):
        if not self.connected:
            raise discord.ClientException("Not connected to voice.")
        if self.is_playing():
            raise discord.ClientException("Already playing audio.")
        self.players.append(FakePlayer(source, after))

    def stop(self):
        self.stops += 1
        if self.player is not None:
            self.player.stop()

    async def move_to(self, channel):
        self.moves.append(channel.id)
        self.channel = channel

    async def disconnect(self):
        self.connected = False
        if self.player is not None:
            self.player.stop()
        self.guild.voice_client = None


def voice_channel(guild, cid, connect_error=None):
    class Fake(discord.VoiceChannel):                    # a real VoiceChannel type, no Discord state
        def __init__(self):
            pass
        id = property(lambda self: cid)
        name = property(lambda self: f"ch{cid}")

        async def connect(self, *, self_deaf):
            if connect_error:
                raise connect_error
            guild.voice_client = FakeVC(guild, self)
            return guild.voice_client
    return Fake()


class Guild:
    def __init__(self):
        self.voice_client = None
        self.channels = {111: voice_channel(self, 111), 222: voice_channel(self, 222)}

    def get_channel(self, cid):
        return self.channels.get(cid)


class Cfg:
    guild_id, channel_id = 1, None


class Bot:
    def __init__(self):
        self.cfg, self.guild, self.follower, self.closed = Cfg(), Guild(), None, False

    def get_guild(self, gid):
        return self.guild

    def is_closed(self):
        return self.closed


class FramePipe:
    """A follower pipe that yields `frames` frames, then nothing (the track has ended)."""

    def __init__(self, frames):
        self.frames, self.aligned = frames, True

    def read_frame(self):
        if self.frames <= 0:
            return None
        self.frames -= 1
        return FRAME


@pytest.fixture
def rig_voice(monkeypatch):
    monkeypatch.setattr(botmod, "PLAYER_RESTART_S", 0)
    b = Bot()
    return b, botmod.DiscordVoice(b)


async def settle():
    for _ in range(3):
        await asyncio.sleep(0)


async def test_idle_join_starts_the_silent_source(rig_voice):
    b, v = rig_voice
    assert await v.join("111") is True
    vc = b.guild.voice_client
    assert len(vc.players) == 1 and vc.is_playing() and isinstance(vc.player.source, RoomAudio)
    src = vc.player.source
    assert src.read() is SILENCE and len(SILENCE) == FRAME_BYTES and not any(SILENCE)   # no room at all
    rig = Rig()
    rig.f.volume, rig.f.muted = 37, False
    b.follower = rig.f                                   # following a room that is paused / has no track
    assert src.read() is SILENCE and rig.f.pipe is None and rig.f.volume == 37


async def test_a_playing_track_replaces_the_silence_without_restarting_the_player(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc, rig = b.guild.voice_client, Rig()
    b.follower = rig.f
    src = vc.player.source
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0))
    rig.f.pipe = FramePipe(3)                            # the track's first aligned frames
    assert src.read() == apply_gain(FRAME, rig.f.gain) and src.read() != SILENCE
    assert len(vc.players) == 1 and vc.stops == 0       # same player, nothing stopped: no gap
    rig.f.muted = True                                   # mute is the follower's, the source only applies it
    assert src.read() == bytes(FRAME_BYTES) and rig.f.muted and rig.f.volume == 80


async def test_track_end_returns_to_silence_on_the_same_player(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc, rig = b.guild.voice_client, Rig()
    b.follower = rig.f
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0))
    rig.f.pipe = FramePipe(1)
    src = vc.player.source
    assert src.read() != SILENCE
    assert src.read() is SILENCE                         # ffmpeg drained: silence on the very next frame
    rig.f.pipe = None                                    # follower stopped the pipe (ended / paused)
    assert src.read() is SILENCE
    b.follower = None                                    # stopped following the room
    assert src.read() is SILENCE
    assert len(vc.players) == 1 and vc.is_playing() and vc.stops == 0


async def test_join_again_or_move_never_stops_the_running_player(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc = b.guild.voice_client
    assert await v.join("111") is True and await v.join("222") is True
    assert vc.moves == [222] and len(vc.players) == 1 and vc.stops == 0 and vc.is_playing()


async def test_explicit_leave_disconnects_and_clears_the_silent_source(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc = b.guild.voice_client
    await v.leave()
    await settle()                                       # the player's after-hook re-check runs and finds no client
    assert b.guild.voice_client is None and not vc.is_playing() and len(vc.players) == 1
    assert v.keep_audio() is False and not v.connected and not v.reconnecting


async def test_explicit_leave_via_the_controller_forgets_the_channel_and_stops_audio(rig_voice):
    from dj.control import BotController
    b, v = rig_voice

    async def nop(*a):
        return None
    v.list_channels = lambda: [{"id": "111", "name": "ch111", "members": 1, "joinable": True}]
    ctl = BotController(v, nop, nop, nop)
    await ctl.startup("111", None)
    vc = b.guild.voice_client
    assert ctl.target == "111" and vc.is_playing()
    await ctl.leave()
    await settle()
    assert ctl.target is None and b.guild.voice_client is None and not vc.is_playing()


async def test_a_player_that_stops_while_connected_is_restarted(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc = b.guild.voice_client
    vc.player.stop(RuntimeError("boom"))                 # e.g. the player gave up waiting out a long reconnect
    await settle()
    assert len(vc.players) == 2 and vc.is_playing()


async def test_no_restart_while_the_bot_is_closing(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc = b.guild.voice_client
    b.closed = True
    vc.player.stop()
    await settle()
    assert len(vc.players) == 1 and not vc.is_playing()


async def test_join_while_the_library_reconnects_never_stops_or_replays(rig_voice):
    b, v = rig_voice
    await v.join("111")
    vc = b.guild.voice_client
    vc.connected = False                                 # 1006: discord.py is reconnecting, client kept
    assert v.reconnecting and not v.connected
    assert await v.join("111") is True                   # same channel: the library has it
    with pytest.raises(VoiceBusy):
        await v.join("222")                              # elsewhere: refuse rather than fight it
    assert vc.stops == 0 and len(vc.players) == 1 and vc.moves == []
    assert v.keep_audio() is False


async def test_client_exception_from_connect_is_voice_busy(rig_voice):
    b, v = rig_voice
    b.guild.channels[111] = voice_channel(b.guild, 111, discord.ClientException("Already connected to a voice channel."))
    with pytest.raises(VoiceBusy):
        await v.join("111")
