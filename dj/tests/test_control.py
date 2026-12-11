"""bot.* commands: volume/mute gain mapping and start/stop transitions, with a fake voice client (no Discord)."""
import asyncio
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
        self.reconnecting = False
        self.channel = (None, None)
        self.joins: list = []
        self.leaves = 0
        self.audio_checks = 0

    def keep_audio(self):
        self.audio_checks += 1
        return False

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
    """A controller wired to fakes: one Rig (follower + fake ffmpeg) per room session it opens."""

    def __init__(self, **voice_kw):
        self.rigs: list[Rig] = []
        self.attached: list[str] = []
        self.detached = 0
        self.voice = FakeVoice(**voice_kw)
        self.sent: list[dict] = []
        self.ctl = BotController(self.voice, self._send, self._attach, self._detach)

    async def _attach(self, room):
        rig = Rig()
        rig.f.room_code, rig.f.active = room, False       # a session starts idle; the controller activates it
        self.rigs.append(rig)
        self.attached.append(room)
        return rig.f

    async def _detach(self):
        self.detached += 1

    async def _send(self, m):
        self.sent.append(m)

    @property
    def rig(self) -> Rig:
        return self.rigs[-1]

    @property
    def last(self):
        return self.sent[-1]

    async def room_plays(self, rig=None, pos=10_000):
        rig = rig or self.rig
        await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=pos))


def idle(**kw):
    return {"type": "bot.state", "connected": False, "following": False, "volume": 80, "muted": False,
            "channelId": None, "channelName": None, "room": None, **kw}


def on(room, cid="999", cname="Configured", **kw):
    return {"type": "bot.state", "connected": True, "following": True, "volume": 80, "muted": False,
            "channelId": cid, "channelName": cname, "room": room, **kw}


ROOM = "BCDFGH"
START = {"type": "bot.start", "room": ROOM}


# ---- volume / mute -> PCM gain ---------------------------------------------------------------------------------
@pytest.mark.parametrize("pct,gain", [(0, 0.0), (1, 0.01), (50, 0.5), (80, 0.8), (100, 1.0)])
async def test_volume_percent_maps_linearly_to_pcm_gain(pct, gain):
    e = Env()
    await e.ctl.handle({"type": "bot.volume", "percent": pct})
    assert e.last == idle(volume=pct)
    await e.ctl.handle(START)
    assert e.rig.f.gain == pytest.approx(gain)                       # applied to the session opened afterwards too
    out = apply_gain(FRAME, e.rig.f.gain)
    assert out[:2] == (FRAME[:2] if pct == 100 else int(round(16384 * gain)).to_bytes(2, "little", signed=True)
                       if gain else bytes(2))


@pytest.mark.parametrize("bad", [101, -1, "50", 50.5, None, True])
async def test_bad_volume_is_ignored_but_state_is_still_reported(bad):
    e = Env()
    await e.ctl.handle({"type": "bot.volume", "percent": bad})
    assert e.ctl.volume == 80 and len(e.sent) == 1 and e.last["volume"] == 80


async def test_mute_is_gain_zero_and_keeps_volume_and_position():
    e = Env()
    await e.ctl.handle(START)
    await e.room_plays()
    spawns, pipe = len(e.rig.spawned), e.rig.f.pipe
    pipe.position_ms = 12_340
    await e.ctl.handle({"type": "bot.volume", "percent": 60})
    await e.ctl.handle({"type": "bot.mute", "muted": True})
    assert e.rig.f.gain == 0.0 and apply_gain(FRAME, e.rig.f.gain) == bytes(len(FRAME))
    assert e.last == on(ROOM, volume=60, muted=True)
    assert len(e.rig.spawned) == spawns and e.rig.f.pipe is pipe and not pipe.stopped      # nothing restarted
    assert pipe.position_ms == 12_340                                                       # position kept
    await e.ctl.handle({"type": "bot.mute", "muted": False})
    assert e.rig.f.gain == pytest.approx(0.6) and e.last["muted"] is False and e.rig.f.pipe is pipe


async def test_bad_mute_is_ignored_but_state_is_reported():
    e = Env()
    await e.ctl.handle({"type": "bot.mute", "muted": "yes"})
    assert e.ctl.muted is False and len(e.sent) == 1


# ---- start / stop -----------------------------------------------------------------------------------------------
async def test_start_joins_voice_opens_the_room_session_and_follows_it_from_the_room_position():
    e = Env()
    await e.ctl.handle(START)
    assert e.voice.joins == [None] and e.voice.connected and e.ctl.following and e.attached == [ROOM]
    assert e.last == on(ROOM)
    assert e.rig.spawned == []                                        # nothing playing yet
    await e.room_plays(pos=10_000)                                    # the session's state arrives
    assert len(e.rig.spawned) == 1 and e.rig.ss == ["10"]


async def test_start_reports_the_room_the_command_named_and_it_is_case_insensitive():
    e = Env()
    await e.ctl.handle({"type": "bot.start", "room": "bcdfgh"})
    assert e.attached == [ROOM] and e.last["room"] == ROOM


async def test_stop_keeps_voice_closes_the_session_and_reports_no_room():
    e = Env()
    await e.ctl.handle(START)
    await e.room_plays()
    pipe, f = e.rig.f.pipe, e.rig.f
    await e.ctl.handle({"type": "bot.stop"})
    assert e.voice.leaves == 0 and e.voice.connected and not e.ctl.following
    assert e.detached == 1 and pipe.stopped and f.pipe is None and f.active is False
    assert e.last == {**idle(), "connected": True, "channelId": "999", "channelName": "Configured"}
    assert e.ctl.room is None and e.ctl.follower is None
    await e.ctl.handle(START)                                         # starting again opens a fresh session
    assert e.attached == [ROOM, ROOM] and len(e.rigs) == 2 and e.last == on(ROOM)
    await e.room_plays()
    assert len(e.rig.spawned) == 1


async def test_start_for_the_room_already_followed_reuses_its_session():
    e = Env()
    await e.ctl.handle(START)
    await e.ctl.handle({"type": "bot.start", "room": ROOM, "channelId": "111"})
    assert e.attached == [ROOM] and e.detached == 0 and e.voice.joins == [None, "111"]
    assert e.last == on(ROOM, cid="111", cname="General")


async def test_switching_rooms_closes_the_old_session_and_opens_the_new_one():
    e = Env()
    await e.ctl.handle({"type": "bot.start", "room": "AAAAAA", "channelId": "111"})
    await e.room_plays()
    first = e.rig
    await e.ctl.handle({"type": "bot.start", "room": "BBBBBB", "channelId": "111"})      # same channel
    assert e.attached == ["AAAAAA", "BBBBBB"] and e.detached == 1 and len(e.rigs) == 2
    assert first.f.active is False and first.spawned[0].stopped          # the old room stopped feeding audio
    assert e.rig is not first and e.rig.f.active and e.ctl.follower is e.rig.f and e.ctl.room == "BBBBBB"
    assert e.voice.leaves == 0                                                            # never left voice
    assert e.last == on("BBBBBB", cid="111", cname="General")
    await e.ctl.handle({"type": "bot.start", "room": "CCCCCC", "channelId": "222"})        # forbidden channel: refused
    assert e.ctl.room == "BBBBBB" and e.detached == 1 and e.sent[-2]["type"] == "error"    # old room untouched
    assert e.last == on("BBBBBB", cid="111", cname="General")


async def test_switching_to_a_different_channel_moves_voice_then_opens_the_new_room():
    e = Env()
    await e.ctl.handle({"type": "bot.start", "room": "AAAAAA", "channelId": "111"})
    await e.ctl.handle({"type": "bot.start", "room": "BBBBBB"})                           # no channel: configured one
    assert e.voice.joins == ["111", None] and e.last == on("BBBBBB")


async def test_start_with_nowhere_to_go_reports_not_following_and_closes_nothing_open():
    e = Env(can_join=False)
    await e.ctl.handle(START)
    assert not e.ctl.following and e.attached == [] and e.ctl.room is None
    assert [m["type"] for m in e.sent] == ["error", "bot.state"] and e.sent[0]["code"] == "no_channel"
    assert e.sent[0]["room"] == ROOM and e.last == idle()


async def test_start_without_a_room_and_none_current_is_an_error():
    e = Env()
    await e.ctl.handle({"type": "bot.start"})
    assert e.sent[0]["code"] == "no_room" and e.voice.joins == [] and e.last == idle()


async def test_commands_never_raise_and_state_is_sent_anyway():
    e = Env(join_error=RuntimeError("voice gateway exploded"))
    await e.ctl.handle(START)
    assert len(e.sent) == 1 and e.last["following"] is False
    await e.ctl.handle({"type": "bot.nope"})
    await e.ctl.handle({})
    await e.ctl.handle({"type": "bot.start", "room": 5})
    assert [m["type"] for m in e.sent[1:]] == ["bot.state", "bot.state", "error", "bot.state"]

    async def broken(_m):
        raise ConnectionError("socket closed")
    e.ctl._send = broken
    await e.ctl.handle({"type": "bot.mute", "muted": True})                     # a dead socket is logged, not raised
    assert e.ctl.muted is True


async def test_stop_never_touches_voice_volume_or_mute():
    e = Env()
    await e.ctl.handle(START)
    await e.ctl.handle({"type": "bot.volume", "percent": 33})
    await e.ctl.handle({"type": "bot.mute", "muted": True})
    joins = list(e.voice.joins)

    async def boom():
        raise AssertionError("stop must not leave voice")
    e.voice.leave = boom
    await e.ctl.handle({"type": "bot.stop"})
    assert e.voice.joins == joins and e.last["connected"] is True and e.last["following"] is False
    assert e.last["room"] is None and e.last["volume"] == 33 and e.last["muted"] is True


async def test_room_gone_stops_following_and_stays_in_voice():
    e = Env()
    await e.ctl.handle(START)
    await e.ctl.room_gone()
    assert e.last["connected"] is True and e.last["following"] is False and e.last["room"] is None
    assert e.voice.leaves == 0 and e.detached == 1


async def test_explicit_leave_leaves_voice_and_forgets_the_channel():
    e = Env()
    await e.ctl.handle(START)
    assert await e.ctl.leave() is True
    assert e.voice.leaves == 1 and e.ctl.target is None and not e.ctl.following
    e.ctl.voice_dropped()                                     # nothing to rejoin after an explicit leave
    assert e.ctl._rejoin_task is None


# ---- staying in voice -----------------------------------------------------------------------------------------------
class Rejoin(Env):
    def __init__(self, grace=10.0, **kw):
        super().__init__(**kw)
        self.slept: list[float] = []
        self.remembered: list = []
        self.during_sleep = None          # callable(n) run at each sleep: lets a test change the voice mid-wait

        async def nosleep(d):
            self.slept.append(d)
            if self.during_sleep is not None:
                self.during_sleep(len(self.slept))
        self.ctl = BotController(self.voice, self._send, self._attach, self._detach, rejoin_grace=grace,
                                 sleep=nosleep, on_channel=self.remembered.append)


async def test_bot_start_with_a_different_channel_moves_voice_and_never_leaves():
    e = Env()
    await e.ctl.handle({**START, "channelId": "111"})
    await e.ctl.handle({"type": "bot.start", "room": ROOM, "channelId": "111"})
    e.voice.channel = ("x", "x")
    await e.ctl.handle({"type": "bot.start", "room": ROOM, "channelId": "111"})
    assert e.voice.joins == ["111", "111", "111"] and e.voice.leaves == 0
    CHANNELS.append({"id": "333", "name": "Other", "members": 0, "joinable": True})
    try:
        await e.ctl.handle({"type": "bot.start", "room": ROOM, "channelId": "333"})
    finally:
        CHANNELS.pop()
    assert e.voice.joins[-1] == "333" and e.voice.leaves == 0 and e.ctl.target == "333"


async def test_watcher_joins_once_after_the_grace_window_when_the_library_gave_up():
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected, e.voice.channel = False, (None, None)       # dropped, and no voice client left
    e.voice.joins.clear()
    e.ctl.voice_dropped()
    await e.ctl._rejoin_task
    assert e.slept == [10.0]                                       # nothing before the grace period
    assert e.voice.joins == ["111"] and e.voice.connected and e.voice.leaves == 0
    assert e.ctl.following and e.last["channelId"] == "111"


async def test_watcher_does_nothing_while_the_library_reconnects_and_never_joins_over_it(caplog):
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected, e.voice.reconnecting = False, True          # 1006 -> discord.py "Reconnecting in ~1 s"
    e.voice.joins.clear()

    def library_finishes(n):
        if n == 3:                                                 # still reconnecting for two grace windows
            e.voice.connected, e.voice.reconnecting = True, False
    e.during_sleep = library_finishes
    with caplog.at_level("INFO", logger="naz-music.control"):
        e.ctl.voice_dropped()
        e.ctl.voice_dropped()                                      # a second event does not start a second watcher
        assert await e.ctl._rejoin_task is True
    assert e.voice.joins == [] and e.slept == [10.0] * 3
    assert e.voice.audio_checks == 1                               # only makes sure the silent player is running
    assert [r.message for r in caplog.records if "rejoin" in r.message or "voice back" in r.message] == [
        "voice back in channel=111 (discord.py reconnected)"]


async def test_watcher_joins_once_when_the_library_stops_reconnecting_without_success():
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected, e.voice.reconnecting = False, True
    e.voice.joins.clear()
    e.during_sleep = lambda n: setattr(e.voice, "reconnecting", n < 2)   # library gives up during the 2nd wait
    e.ctl.voice_dropped()
    await e.ctl._rejoin_task
    assert e.voice.joins == ["111"] and e.slept == [10.0, 10.0]


async def test_rejoin_is_a_single_attempt_with_one_warning(caplog):
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected, e.voice.channel, e.voice.can_join = False, (None, None), False
    e.voice.joins.clear()
    with caplog.at_level("WARNING"):
        e.ctl.voice_dropped()
        assert await e.ctl._rejoin_task is False
    assert e.voice.joins == ["111"] and e.slept == [10.0]
    assert len([r for r in caplog.records if "could not rejoin" in r.message]) == 1


async def test_client_exception_on_rejoin_means_the_library_has_it_not_a_failure(caplog):
    from dj.control import VoiceBusy
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected, e.voice.join_error = False, VoiceBusy("Already connected to a voice channel.")
    e.voice.joins.clear()
    with caplog.at_level("INFO", logger="naz-music.control"):
        e.ctl.voice_dropped()
        assert await e.ctl._rejoin_task is False
    assert e.voice.joins == ["111"]                                # one attempt, no retry loop
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    assert [r.message for r in caplog.records if "rejoin" in r.message] == [
        "rejoin 111: library already handling it (Already connected to a voice channel.)"]


async def test_rejoin_never_picks_another_channel_after_a_move_or_leave():
    e = Rejoin()
    await e.ctl.handle({**START, "channelId": "111"})
    e.voice.connected = False
    e.voice.joins.clear()
    e.ctl.voice_dropped()
    await e.ctl.leave()                                            # explicit leave while the rejoin was pending
    await asyncio.sleep(0)
    assert e.voice.joins == []


async def test_startup_joins_cfg_channel_id_first():
    e = Rejoin()
    assert await e.ctl.startup("111", "222") == "111"
    assert e.voice.joins == ["111"] and e.remembered == ["111"] and not e.ctl.following
    assert e.ctl.state()["connected"] is True and e.ctl.state()["room"] is None


async def test_startup_falls_back_to_the_previous_channel_when_joinable():
    e = Rejoin()
    assert await e.ctl.startup(None, "111") == "111" and e.voice.joins == ["111"]


async def test_startup_unusable_channels_join_nothing_and_do_not_retry(caplog):
    for cfg, prev in [(None, None), (None, "222"), (None, "333"), ("333", "111"), ("222", "111")]:
        e = Rejoin()
        with caplog.at_level("INFO"):
            assert await e.ctl.startup(cfg, prev) is None
        assert e.voice.joins == [] and e.ctl.target is None and e.ctl._rejoin_task is None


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
    await e.ctl.handle({**START, "channelId": "111"})
    assert e.voice.joins == ["111"] and e.ctl.following
    assert e.last == on(ROOM, cid="111", cname="General")


@pytest.mark.parametrize("cid,code", [("333", "bad_channel"), ("", "bad_channel"), ("222", "no_permission"),
                                      (42, "bad_channel")])
async def test_start_with_an_unknown_or_forbidden_channel_errors_without_touching_voice_or_rooms(cid, code):
    e = Env()
    await e.ctl.handle({**START, "channelId": cid})
    assert e.voice.joins == [] and e.voice.leaves == 0 and not e.ctl.following and e.attached == []
    assert e.sent[0]["type"] == "error" and e.sent[0]["code"] == code and e.sent[0]["message"]
    assert e.sent[0]["room"] == ROOM
    assert e.last == idle()                                                   # state unchanged


async def test_start_without_a_channel_falls_back_to_the_configured_one():
    e = Env()
    await e.ctl.handle(START)
    assert e.voice.joins == [None] and e.last["channelName"] == "Configured"


# ---- the lobby socket ---------------------------------------------------------------------------------------------------
class FakeSocket:
    def __init__(self, frames, close_code=None):
        self.frames, self.sent, self.close_code = list(frames), [], close_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for f in self.frames:
            yield f if isinstance(f, str) else json.dumps(f)


async def test_lobby_link_reconnects_reports_on_every_open_and_survives_bad_frames(monkeypatch):
    import asyncio

    import dj.session as sess
    from dj.session import LobbyLink

    sockets = [FakeSocket(["not json", "[1]", {"type": "bot.volume", "percent": 10}]),
               ConnectionError("network down"),
               FakeSocket([{"type": "bot.volume", "percent": 20}])]
    opened, got = [], []

    def connect(url):
        s = sockets.pop(0) if sockets else None
        if isinstance(s, Exception):
            raise s
        if s is None:
            raise asyncio.CancelledError
        return s

    async def on_open():
        opened.append(len(got))

    async def handler(m):
        got.append(m["percent"])

    real_sleep = asyncio.sleep
    waits = []

    async def fast_sleep(t):
        waits.append(t)
        await real_sleep(0)
    monkeypatch.setattr(sess.asyncio, "sleep", fast_sleep)
    link = LobbyLink("wss://x/ws?renderer=bot&key=k", connect, handler, on_open)
    link.start()
    await real_sleep(0.05)
    await link.stop()
    assert link.connects == 2 and opened == [0, 1]       # reported on both connections, after the drop too
    assert got == [10, 20]                               # bad frames skipped, later frames still handled
    assert 1.0 in waits                                  # backed off, then reconnected
    with pytest.raises(ConnectionError):
        await link.send({"type": "x"})                    # no socket while disconnected: the controller logs it


def test_lobby_url_carries_the_key_and_no_room():
    from dj.session import lobby_url
    u = lobby_url("https://listen.tinymong.dev", "k e/y", "naz-music-1")
    assert u.startswith("wss://listen.tinymong.dev/ws?renderer=bot&key=k+e%2Fy&") and "room=" not in u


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


# ---- wiring ---------------------------------------------------------------------------------------------------------
async def test_pump_still_routes_bot_messages_to_a_handler_and_room_events_to_the_follower():
    rig = Rig()
    got = []

    async def on_bot(m):
        got.append(m["type"])
    ws = FakeWS([{"type": "bot.volume", "percent": 25}, rig.state(queue=[T1], playing=False)])
    await pump(ws, rig.f, on_bot=on_bot)
    assert got == ["bot.volume"] and rig.f.current == T1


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
