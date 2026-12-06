"""bot.* commands: volume/mute gain mapping and start/stop transitions, with a fake voice client (no Discord)."""
import json

import pytest

from dj.config import load
from dj.control import BotController
from dj.session import pump, ws_url
from dj.timeline import apply_gain
from tests.conftest import T1, FakeWS, Rig

FRAME = bytes([0x00, 0x40]) * 1920          # constant s16le sample 0x4000 = 16384


class FakeVoice:
    def __init__(self, can_join=True, join_error=None):
        self.connected, self.can_join, self.join_error = False, can_join, join_error
        self.joins: list = []
        self.leaves = 0

    async def join(self, channel=None):
        self.joins.append(channel)
        if self.join_error:
            raise self.join_error
        if not self.can_join:
            return False
        self.connected = True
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
    assert e.last == {"type": "bot.state", "connected": False, "following": False, "volume": pct, "muted": False}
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
    assert e.last == {"type": "bot.state", "connected": True, "following": True, "volume": 60, "muted": True}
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
    assert e.last == {"type": "bot.state", "connected": True, "following": True, "volume": 80, "muted": False}
    assert len(e.rig.spawned) == 1 and e.rig.ss == ["13"]            # resumed at the room position (10 s + 3 s)


async def test_stop_leaves_voice_stops_audio_keeps_tracking_and_can_start_again():
    e = Env()
    await e.ctl.handle({"type": "bot.start"})
    await e.room_plays()
    pipe = e.rig.f.pipe
    await e.ctl.handle({"type": "bot.stop"})
    assert e.voice.leaves == 1 and not e.voice.connected and not e.ctl.following
    assert pipe.stopped and e.rig.f.pipe is None
    assert e.last == {"type": "bot.state", "connected": False, "following": False, "volume": 80, "muted": False}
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
