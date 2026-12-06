"""bot.* commands: volume/mute gain mapping and start/stop transitions, with a fake voice client (no Discord)."""
import json

import pytest

from dj.config import load
from dj.control import BotController
from dj.session import pump, ws_url
from dj.timeline import apply_gain
from tests.conftest import T1, FakeWS, Rig

FRAME = bytes([0x00, 0x40]) * 1920          # constant s16le sample 0x4000 = 16384


CHANNELS = [{"id": "111", "name": "General", "members": 3, "joinable": True},
            {"id": "222", "name": "Locked", "members": 0, "joinable": False}]


class FakeVoice:
    def __init__(self, can_join=True, join_error=None):
        self.connected, self.can_join, self.join_error = False, can_join, join_error
        self.channel = (None, None)
        self.joins: list = []
        self.leaves = 0

    def list_channels(self):
        return [dict(c) for c in CHANNELS]

    async def join(self, channel=None):
        self.joins.append(channel)
        if self.join_error:
            raise self.join_error
        if not self.can_join:
            return False
        self.connected = True
        named = {c["id"]: c["name"] for c in CHANNELS}
        self.channel = (channel, named[channel]) if isinstance(channel, str) else ("999", "Configured")
        return True

    async def leave(self):
        self.leaves += 1
        self.connected = False


class Env:
    def __init__(self, **voice_kw):
        self.rig = Rig()
        self.rig.f.active = False               # the bot attaches idle: it follows the room only after bot.start
        self.voice = FakeVoice(**voice_kw)
        self.sent: list[dict] = []
        self.ctl = BotController(self.rig.f, self.voice, self._send)

    async def _send(self, m):
        self.sent.append(m)

    @property
    def last(self):
        return self.sent[-1]

    async def room_plays(self):
        await self.rig.f.on_message(self.rig.state(queue=[T1], playing=True, pos=10_000))


# ---- volume / mute -> PCM gain ---------------------------------------------------------------------------------
@pytest.mark.parametrize("pct,gain", [(0, 0.0), (1, 0.01), (50, 0.5), (80, 0.8), (100, 1.0)])
async def test_volume_percent_maps_linearly_to_pcm_gain(pct, gain):
    e = Env()
    await e.ctl.handle({"type": "bot.volume", "percent": pct})
    assert e.rig.f.gain == pytest.approx(gain)
    assert e.last == {"type": "bot.state", "connected": False, "following": False, "volume": pct, "muted": False, "channelId": None, "channelName": None}
    out = apply_gain(FRAME, e.rig.f.gain)
    assert out[:2] == (FRAME[:2] if pct == 100 else int(round(16384 * gain)).to_bytes(2, "little", signed=True)
                       if gain else bytes(2))


@pytest.mark.parametrize("bad", [101, -1, "50", 50.5, None, True])
async def test_bad_volume_is_ignored_but_state_is_still_reported(bad):
    e = Env()
    await e.ctl.handle({"type": "bot.volume", "percent": bad})
    assert e.rig.f.volume == 80 and len(e.sent) == 1 and e.last["volume"] == 80


async def test_mute_is_gain_zero_and_keeps_volume_and_position():
    e = Env()
    await e.ctl.start()
    await e.room_plays()
    spawns, pipe = len(e.rig.spawned), e.rig.f.pipe
    pipe.position_ms = 12_340
    await e.ctl.handle({"type": "bot.volume", "percent": 60})
    await e.ctl.handle({"type": "bot.mute", "muted": True})
    assert e.rig.f.gain == 0.0 and apply_gain(FRAME, e.rig.f.gain) == bytes(len(FRAME))
    assert e.last == {"type": "bot.state", "connected": True, "following": True, "volume": 60, "muted": True, "channelId": "999", "channelName": "Configured"}
    assert len(e.rig.spawned) == spawns and e.rig.f.pipe is pipe and not pipe.stopped      # nothing restarted
    assert pipe.position_ms == 12_340                                                       # position kept
    await e.ctl.handle({"type": "bot.mute", "muted": False})
    assert e.rig.f.gain == pytest.approx(0.6) and e.last["muted"] is False and e.rig.f.pipe is pipe


async def test_bad_mute_is_ignored_but_state_is_reported():
    e = Env()
    await e.ctl.handle({"type": "bot.mute", "muted": "yes"})
    assert e.rig.f.muted is False and len(e.sent) == 1


# ---- start / stop -----------------------------------------------------------------------------------------------
async def test_idle_bot_follows_the_room_state_but_makes_no_audio():
    e = Env()
    await e.room_plays()
    assert e.rig.spawned == [] and e.rig.resolves == []
    assert e.rig.f.playing and e.rig.f.current == T1                 # still tracking the room


async def test_start_joins_voice_follows_from_the_room_position_and_reports():
    e = Env()
    await e.room_plays()
    e.rig.clock.t += 3_000
    await e.ctl.handle({"type": "bot.start"})
    assert e.voice.joins == [None] and e.voice.connected and e.ctl.following
    assert e.last == {"type": "bot.state", "connected": True, "following": True, "volume": 80, "muted": False, "channelId": "999", "channelName": "Configured"}
    assert len(e.rig.spawned) == 1 and e.rig.ss == ["13"]            # resumed at the room position (10 s + 3 s)


async def test_stop_leaves_voice_stops_audio_keeps_tracking_and_can_start_again():
    e = Env()
    await e.ctl.handle({"type": "bot.start"})
    await e.room_plays()
    pipe = e.rig.f.pipe
    await e.ctl.handle({"type": "bot.stop"})
    assert e.voice.leaves == 1 and not e.voice.connected and not e.ctl.following
    assert pipe.stopped and e.rig.f.pipe is None
    assert e.last == {"type": "bot.state", "connected": False, "following": False, "volume": 80, "muted": False, "channelId": None, "channelName": None}
    n = len(e.rig.spawned)
    await e.rig.f.on_message(e.rig.track_msg({**T1, "key": "qobuz:2"}, 1))     # room moves on while stopped
    await e.rig.f.tick()
    assert len(e.rig.spawned) == n                                              # no audio, no ffmpeg
    await e.ctl.handle({"type": "bot.start"})
    assert e.ctl.following and len(e.rig.spawned) == n + 1 and e.rig.resolves[-1] == "qobuz:2"


async def test_start_with_nowhere_to_go_reports_not_following():
    e = Env(can_join=False)
    await e.ctl.handle({"type": "bot.start"})
    assert not e.ctl.following and e.last["following"] is False and e.last["connected"] is False
    assert e.rig.f.active is False


async def test_commands_never_raise_and_state_is_sent_anyway():
    e = Env(join_error=RuntimeError("voice gateway exploded"))
    await e.ctl.handle({"type": "bot.start"})
    assert len(e.sent) == 1 and e.last["following"] is False
    await e.ctl.handle({"type": "bot.nope"})
    await e.ctl.handle({})
    assert len(e.sent) == 3

    async def broken(_m):
        raise ConnectionError("socket closed")
    e.ctl._send = broken
    await e.ctl.handle({"type": "bot.mute", "muted": True})                     # a dead socket is logged, not raised
    assert e.rig.f.muted is True


async def test_stop_failure_still_reports():
    e = Env()
    await e.ctl.handle({"type": "bot.start"})

    async def boom():
        raise RuntimeError("disconnect failed")
    e.voice.leave = boom
    await e.ctl.handle({"type": "bot.stop"})
    assert e.last["following"] is False and len(e.sent) == 2


# ---- wiring -------------------------------------------------------------------------------------------------------
async def test_pump_routes_bot_commands_to_the_controller_reports_on_open_and_keeps_the_room_flowing():
    e = Env()
    ws = FakeWS([{"type": "bot.volume", "percent": 25}, e.rig.state(queue=[T1], playing=False),
                 {"type": "bot.mute", "muted": True}])
    await pump(ws, e.rig.f, on_bot=e.ctl.handle, on_open=e.ctl.report)
    assert ws.sent[0] == {"type": "hello", "name": "Naz Music"}
    assert e.sent[0]["volume"] == 80                                           # reported once when the socket opened
    assert e.rig.f.volume == 25 and e.rig.f.muted is True and e.rig.f.current == T1
    assert [m["volume"] for m in e.sent] == [80, 25, 25] and e.sent[-1]["muted"] is True


def test_ws_url_attaches_as_renderer_only_with_a_key_and_config_hides_it():
    plain = ws_url("https://listen.tinymong.dev", "BCDFGH", "naz-music-1")
    assert "renderer" not in plain and "key=" not in plain
    u = ws_url("https://listen.tinymong.dev", "BCDFGH", "naz-music-1", bot_key="k e/y")
    assert u.endswith("&renderer=bot&key=k+e%2Fy") and u.startswith("wss://listen.tinymong.dev/ws?room=BCDFGH")
    env = {"DISCORD_TOKEN": "T" * 20, "GUILD_ID": "123456789012345678", "ORIGIN_BASE": "https://o.example/addon/x",
           "BOT_KEY": "SUPERSECRETBOTKEY"}
    c = load(env)
    assert c.bot_key == "SUPERSECRETBOTKEY" and "SUPERSECRETBOTKEY" not in repr(c) + str(c)
    assert load({k: v for k, v in env.items() if k != "BOT_KEY"}).bot_key is None


# ---- channels chosen in the app ------------------------------------------------------------------------------------
async def test_channel_list_is_reported_on_open_and_on_request_in_the_exact_wire_shape():
    e = Env()
    await e.ctl.on_open()
    assert [m["type"] for m in e.sent] == ["bot.state", "bot.channels"]
    assert e.sent[1] == {"type": "bot.channels", "channels": [
        {"id": "111", "name": "General", "members": 3, "joinable": True},
        {"id": "222", "name": "Locked", "members": 0, "joinable": False}]}
    await e.ctl.handle({"type": "bot.channels.request"})
    assert e.sent[-1]["type"] == "bot.channels" and len(e.sent) == 3        # a request answers with the list only


async def test_start_with_a_listed_channel_joins_it_and_state_names_it():
    e = Env()
    await e.ctl.handle({"type": "bot.start", "channelId": "111"})
    assert e.voice.joins == ["111"] and e.ctl.following
    assert e.last == {"type": "bot.state", "connected": True, "following": True, "volume": 80, "muted": False,
                      "channelId": "111", "channelName": "General"}


@pytest.mark.parametrize("cid,code", [("333", "bad_channel"), ("", "bad_channel"), ("222", "no_permission"),
                                      (42, "bad_channel")])
async def test_start_with_an_unknown_or_forbidden_channel_errors_without_touching_voice(cid, code):
    e = Env()
    await e.ctl.handle({"type": "bot.start", "channelId": cid})
    assert e.voice.joins == [] and e.voice.leaves == 0 and not e.ctl.following and e.rig.f.active is False
    assert e.sent[0]["type"] == "error" and e.sent[0]["code"] == code and e.sent[0]["message"]
    assert e.last == {"type": "bot.state", "connected": False, "following": False, "volume": 80, "muted": False,
                      "channelId": None, "channelName": None}               # state unchanged


async def test_a_bad_channel_while_already_playing_leaves_the_current_channel_alone():
    e = Env()
    await e.ctl.handle({"type": "bot.start", "channelId": "111"})
    e.sent.clear()
    await e.ctl.handle({"type": "bot.start", "channelId": "222"})
    assert e.voice.joins == ["111"] and e.ctl.following and e.voice.leaves == 0
    assert [m["type"] for m in e.sent] == ["error", "bot.state"]
    assert e.last["channelId"] == "111" and e.last["following"] is True


async def test_start_without_a_channel_falls_back_to_the_configured_one():
    e = Env()
    await e.ctl.handle({"type": "bot.start"})
    assert e.voice.joins == [None] and e.last["channelName"] == "Configured"


async def test_nowhere_to_join_sends_an_error_then_the_unchanged_state():
    e = Env(can_join=False)
    await e.ctl.handle({"type": "bot.start"})
    assert [m["type"] for m in e.sent] == ["error", "bot.state"] and e.sent[0]["code"] == "no_channel"


# ---- discord.py mapping with a fake guild (no Discord) ---------------------------------------------------------------
def test_describe_channels_maps_members_permissions_and_excludes_stage_from_joinable(monkeypatch):
    import discord

    from dj import bot as botmod

    class Perms:
        def __init__(self, v, c, s):
            self.view_channel, self.connect, self.speak = v, c, s

    def fake(kind, id, name, pos, n, perms):
        class Fake(kind):                               # a real VoiceChannel/StageChannel type, no Discord state
            def __init__(self):
                pass
            id = property(lambda self: id)
            name = property(lambda self: name)
            position = property(lambda self: pos)
            members = property(lambda self: list(range(n)))

            def permissions_for(self, me):
                return perms
        return Fake()

    class Guild:
        voice_channels = [fake(discord.VoiceChannel, 3, "Late", 2, 0, Perms(True, True, True)),
                          fake(discord.VoiceChannel, 1, "General", 0, 4, Perms(True, True, True)),
                          fake(discord.VoiceChannel, 2, "No speak", 1, 1, Perms(True, True, False)),
                          fake(discord.VoiceChannel, 4, "Hidden", 3, 0, Perms(False, True, True)),
                          fake(discord.VoiceChannel, 5, "No connect", 4, 0, Perms(True, False, True))]
        stage_channels = [fake(discord.StageChannel, 6, "Stage", 0, 2, Perms(True, True, True))]

    got = botmod.describe_channels(Guild, me=object())
    assert [(c["id"], c["name"], c["members"], c["joinable"]) for c in got] == [
        ("1", "General", 4, True), ("6", "Stage", 2, False), ("2", "No speak", 1, False), ("3", "Late", 0, True),
        ("4", "Hidden", 0, False), ("5", "No connect", 0, False)]
    assert all(isinstance(c["id"], str) and isinstance(c["joinable"], bool) for c in got)
