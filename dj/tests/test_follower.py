import asyncio
import json

import httpx
import pytest

from dj.session import make_resolver, new_client_id, pump, ws_url
from dj.follower import RESTART_COOLDOWN_MS, RETRY_EVERY_MS, STARTUP_TIMEOUT_MS
from tests.conftest import FakeWS, Rig, T1, T2, ss_of


# ---- the headline: a track event and a seek each restart ffmpeg exactly once, at the right -ss ---------
async def test_track_event_and_timeline_seek_each_trigger_exactly_one_restart_over_a_fake_websocket():
    rig = Rig()
    c = rig.clock
    seen = {}

    class Steps(FakeWS):
        async def _gen(self):
            yield json.dumps(rig.state(queue=[T1]))
            seen["after_state"] = len(rig.spawned)
            yield json.dumps(rig.track_msg(T1))
            seen["after_track"] = (len(rig.spawned), rig.ss[:])
            c.t += 5_000
            yield json.dumps(rig.timeline(True, 42_500))      # seek while playing
            seen["after_seek"] = (len(rig.spawned), rig.ss[:])
            c.t += 1_000
            yield json.dumps(rig.timeline(False, 43_500))     # pause
            seen["after_pause"] = (len(rig.spawned), rig.spawned[-1].stopped)
            c.t += 2_000
            yield json.dumps(rig.timeline(True, 43_500))      # resume: room position has not moved while paused
            seen["after_resume"] = (len(rig.spawned), rig.ss[:])

    ws = Steps([])
    await pump(ws, rig.f)

    assert ws.sent == [{"type": "hello", "name": "Naz Music"}]
    assert seen["after_state"] == 0                                   # nothing playing -> no ffmpeg
    assert seen["after_track"] == (1, [None])                         # exactly one restart, no -ss at 0
    assert seen["after_seek"] == (2, [None, "42.5"])                  # exactly one more, at the seek position
    assert seen["after_pause"] == (2, True)                           # pause: no restart, pipe stopped
    assert seen["after_resume"] == (3, [None, "42.5", "43.5"])        # resume: one restart at the held position
    assert rig.resolves == ["mono:1"]                                 # the resolved URL was reused, not re-fetched
    a = rig.spawned[1].args
    assert a[a.index("-i") + 1] == "https://cdn.example/mono_1.flac" and a[a.index("-headers") + 1] == "X-T: 1\r\n"


async def test_track_event_restarts_even_when_one_is_already_playing(rig):
    await rig.f.on_message(rig.state(queue=[T1, T2], playing=True, pos=0))
    assert rig.ss == [None]
    rig.clock.t += 3_000
    await rig.f.on_message(rig.track_msg(T2, 1))
    assert len(rig.spawned) == 2 and rig.spawned[0].stopped and rig.ss[1] is None
    assert rig.resolves == ["mono:1", "qobuz:2"]
    assert rig.f.index == 1 and rig.f.current["key"] == "qobuz:2"


async def test_join_replay_starts_at_the_room_position(rig):
    rig.clock.t = 5_000_000
    msg = rig.state(queue=[T1], playing=True, pos=30_000, at=4_990_000, server_time=5_000_000)
    await rig.f.on_message(msg)
    assert rig.ss == ["40"]  # 30 s + 10 s elapsed since `at`


async def test_server_clock_offset_is_applied(rig):
    rig.clock.t = 1_000_000
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0, at=9_000_000, server_time=9_000_000))
    assert rig.f.sync.offset_ms == 8_000_000
    rig.clock.t += 2_000
    assert rig.f.target_ms() == 2_000


async def test_state_broadcasts_do_not_restart_when_in_sync(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0))
    for _ in range(3):  # membership changes re-broadcast the state; the pipe keeps pace with the room
        rig.clock.t += 2_000
        rig.spawned[-1].position_ms = rig.f.target_ms() + 120
        await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0, at=1_000_000))
    assert len(rig.spawned) == 1


async def test_state_with_pipe_over_300ms_off_restarts_once(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0))
    rig.clock.t += 4_000
    rig.spawned[-1].position_ms = rig.f.target_ms() - 301
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=0, at=1_000_000))
    assert len(rig.spawned) == 2 and rig.ss[1] == "4"


async def test_state_pausing_the_room_stops_the_pipe(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    await rig.f.on_message(rig.state(queue=[T1], playing=False, pos=12_000))
    assert rig.spawned[-1].stopped and rig.f.pipe is None
    assert rig.f.target_ms() == 12_000
    await rig.f.on_message({"type": "queue", "queue": [T1, T2]})
    assert len(rig.f.queue) == 2 and len(rig.spawned) == 1  # queue edits never touch the pipe


# ---- drift on tick() ---------------------------------------------------------------------------------------
async def test_tick_restarts_only_past_300ms_and_respects_cooldown(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    rig.clock.t += RESTART_COOLDOWN_MS
    p = rig.spawned[-1]
    p.position_ms = rig.f.target_ms() + 300
    await rig.f.tick()
    assert len(rig.spawned) == 1                      # exactly 300: leave it
    p.position_ms = rig.f.target_ms() + 450
    await rig.f.tick()
    assert len(rig.spawned) == 2 and p.stopped        # 450 ahead: restart
    rig.spawned[-1].position_ms = rig.f.target_ms() - 5_000
    rig.clock.t += 500
    await rig.f.tick()
    assert len(rig.spawned) == 2                      # inside the cooldown: no restart loop
    rig.clock.t += RESTART_COOLDOWN_MS
    await rig.f.tick()
    assert len(rig.spawned) == 3


async def test_pipe_that_never_produces_audio_is_restarted(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    rig.spawned[-1].started = False
    rig.spawned[-1].has_audio = False
    rig.spawned[-1].aligned = False
    rig.clock.t += STARTUP_TIMEOUT_MS - 1
    await rig.f.tick()
    assert len(rig.spawned) == 1
    rig.clock.t += 2
    await rig.f.tick()
    assert len(rig.spawned) == 2


# ---- never crash on bad URLs --------------------------------------------------------------------------------
async def test_bad_resolve_is_logged_skipped_and_the_room_continues():
    rig = Rig(resolve_error=httpx.HTTPStatusError("502", request=None, response=None))
    await rig.f.on_message(rig.state(queue=[T1], playing=True))      # must not raise
    assert rig.spawned == [] and rig.f.pipe is None
    rig.resolve_error = None
    await rig.f.on_message(rig.track_msg(T2, 1))                      # the next track plays normally
    assert len(rig.spawned) == 1 and rig.f.current["key"] == "qobuz:2"


async def test_spawn_failure_is_skipped_too():
    rig = Rig(spawn_error=FileNotFoundError("ffmpeg"))
    await rig.f.on_message(rig.track_msg(T1))
    assert rig.f.pipe is None
    rig.spawn_error = None
    await rig.f.on_message(rig.timeline(True, 1_000))
    assert len(rig.spawned) == 1


async def test_non_http_stream_url_is_rejected_without_spawning():
    rig = Rig()

    async def evil(key):
        from dj.follower import Stream
        return Stream(url="file:///etc/passwd")

    rig.f.resolve = evil
    await rig.f.on_message(rig.track_msg(T1))
    assert rig.spawned == [] and rig.f.pipe is None


async def test_failed_track_is_retried_with_spacing_and_a_cap(rig):
    rig.resolve_error = RuntimeError("down")
    await rig.f.on_message(rig.track_msg(T1))
    assert rig.resolves == ["mono:1"]
    await rig.f.tick()
    assert len(rig.resolves) == 1                                      # too soon
    for expected in (2, 3, 3):
        rig.clock.t += RETRY_EVERY_MS
        await rig.f.tick()
        assert len(rig.resolves) == expected                           # capped at 3 attempts
    rig.resolve_error = None
    await rig.f.on_message(rig.track_msg(T1))                          # a new track event resets the budget
    assert len(rig.spawned) == 1


async def test_ffmpeg_dying_mid_track_is_retried_but_natural_end_is_not(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    p = rig.spawned[-1]
    p.alive, p.position_ms = False, 60_000
    await rig.f.tick()
    assert rig.f.pipe is None and rig.f.pipe is None
    rig.clock.t += RETRY_EVERY_MS
    await rig.f.tick()
    assert len(rig.spawned) == 2                                       # came back after the failure
    q = rig.spawned[-1]
    q.alive, q.position_ms = False, T1["durationMs"] - 200
    await rig.f.tick()
    rig.clock.t += RETRY_EVERY_MS * 3
    await rig.f.tick()
    assert len(rig.spawned) == 2 and rig.f.pipe is None                # finished: stay quiet until the room moves


async def test_restart_superseded_while_resolving_never_spawns():
    rig = Rig()
    rig.gate = asyncio.Event()
    t = asyncio.create_task(rig.f.on_message(rig.track_msg(T1)))
    await asyncio.sleep(0)
    await rig.f.on_message(rig.timeline(False, 0))                     # pause arrives mid-resolve
    rig.gate.set()
    await t
    assert rig.spawned == [] and rig.f.pipe is None


async def test_start_past_the_end_of_the_track_is_skipped(rig):
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=T1["durationMs"] + 5_000))
    assert rig.spawned == []


async def test_garbage_and_unknown_messages_are_ignored(rig):
    for m in ({"type": "nope"}, {"type": "pong"}, {"type": "pong", "t0": "x", "serverTime": 1}, {"type": "error", "code": "x"}):
        await rig.f.on_message(m)
    ws = FakeWS(["not json", "[1]", "3", json.dumps({"type": "track"}), json.dumps(rig.state(queue=[T1]))])
    await pump(ws, rig.f)  # a malformed event is logged, the loop carries on, and nothing raises
    assert rig.f.queue == [T1]


# ---- /music now ---------------------------------------------------------------------------------------------------
async def test_now_text(rig):
    assert "nothing playing" in rig.f.now_text()
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=61_000))
    rig.clock.t += 4_000
    t = rig.f.now_text()
    assert "Radiohead — Weird Fishes" in t and "1:05 / 5:00" in t and "playing" in t and "BCDFGH" in t
    await rig.f.on_message(rig.timeline(False, 70_000))
    assert "1:10" in rig.f.now_text() and "paused" in rig.f.now_text()


def test_volume_default_and_gain(rig):
    assert rig.f.volume == 80 and rig.f.gain == pytest.approx(0.8)
    rig.f.volume = 35
    assert rig.f.gain == pytest.approx(0.35)


# ---- pong -> clock ----------------------------------------------------------------------------------------------------
async def test_pong_refines_the_clock(rig):
    await rig.f.on_message(rig.state(queue=[]))
    rig.clock.t = 2_000_000
    await rig.f.on_message({"type": "pong", "t0": 1_999_900, "serverTime": 2_000_150})
    assert rig.f.sync.offset_ms == 2_000_150 - (1_999_900 + 50)


# ---- plumbing: urls, ids, resolver ------------------------------------------------------------------------------------------
def test_ws_url_and_client_id():
    u = ws_url("https://listen.tinymong.dev", "BCDFGH", "naz-music-abcd1234")
    assert u == "wss://listen.tinymong.dev/ws?room=BCDFGH&name=Naz+Music&client=naz-music-abcd1234"
    assert ws_url("http://localhost:8100/", "X2", "c").startswith("ws://localhost:8100/ws?room=X2")
    a, b = new_client_id(), new_client_id()
    assert a.startswith("naz-music-") and a != b and len(a) == len("naz-music-") + 8


async def test_resolver_hits_origin_stream_endpoint_and_parses_it():
    seen = []

    def h(req: httpx.Request):
        seen.append(str(req.url))
        if "bad" in req.url.path:
            return httpx.Response(502, json={"error": "x"})
        return httpx.Response(200, json={"url": "https://cdn/x.flac", "format": "flac", "headers": {"A": "b"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as http:
        r = make_resolver("https://origin.example/addon/TOK", http)
        s = await r("qobuz:8767428")
        assert (s.url, s.headers, s.format) == ("https://cdn/x.flac", {"A": "b"}, "flac")
        assert seen == ["https://origin.example/addon/TOK/stream/qobuz:8767428"]
        with pytest.raises(httpx.HTTPStatusError):
            await r("mono:bad")


async def test_bot_commands_module_imports_and_normalises_codes():
    from dj.bot import normalize_code
    assert normalize_code(" bcdfgh ") == "BCDFGH" and normalize_code("a b") is None
    assert normalize_code("x" * 40) is None and normalize_code("../etc") is None and normalize_code("") is None


async def test_audio_source_gives_silence_without_a_pipe_and_applies_gain(rig):
    from dj.audio import RoomAudio, SILENCE
    from dj.ffmpeg import FRAME_BYTES
    import numpy as np
    src = RoomAudio(rig.f)
    assert src.read() == SILENCE and not src.is_opus()

    class P:
        aligned = True

        def __init__(self):
            self.n = 0

        def read_frame(self):
            self.n += 1
            return np.full(FRAME_BYTES // 2, 10_000, dtype="<i2").tobytes() if self.n == 1 else None

    rig.f.pipe = P()
    out = np.frombuffer(src.read(), dtype="<i2")
    assert out[0] == 8_000 and len(out) == FRAME_BYTES // 2   # default 80%
    assert src.read() == SILENCE                              # underrun -> silence, not end-of-stream

    class Held(P):
        aligned = False

    held = Held()
    rig.f.pipe = held
    assert src.read() == SILENCE and held.n == 0              # not caught up yet: silent, and nothing consumed


async def test_three_failed_resolves_send_one_unplayable_error_and_stop_trying(rig):
    sent = []

    async def on_unplayable(key):
        sent.append(key)

    rig.f.on_unplayable = on_unplayable
    rig.resolve_error = RuntimeError("404")
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    for _ in range(6):
        rig.clock.t += RETRY_EVERY_MS
        await rig.f.tick()
    await asyncio.sleep(0)
    assert rig.resolves == ["mono:1"] * 3 and sent == ["mono:1"]       # 3 attempts, one report
    await rig.f.on_message(rig.timeline(True, 90_000))                 # seek/resume/state do not revive it either
    await rig.f.on_message(rig.state(queue=[T1], playing=True))
    rig.clock.t += RETRY_EVERY_MS * 3
    await rig.f.tick()
    await asyncio.sleep(0)
    assert len(rig.resolves) == 3 and sent == ["mono:1"] and rig.f.pipe is None


async def test_a_new_track_resets_the_budget(rig):
    sent = []

    async def on_unplayable(key):
        sent.append(key)

    rig.f.on_unplayable = on_unplayable
    rig.resolve_error = RuntimeError("404")
    await rig.f.on_message(rig.track_msg(T1))
    for _ in range(3):
        rig.clock.t += RETRY_EVERY_MS
        await rig.f.tick()
    await asyncio.sleep(0)
    assert sent == ["mono:1"]
    await rig.f.on_message(rig.track_msg(T2, 1))                       # fresh budget for the next track
    for _ in range(3):
        rig.clock.t += RETRY_EVERY_MS
        await rig.f.tick()
    await asyncio.sleep(0)
    assert rig.resolves.count("qobuz:2") == 3 and sent == ["mono:1", "qobuz:2"]
    rig.resolve_error = None
    await rig.f.on_message(rig.track_msg(T1))                          # the same key again, new event: tried again
    assert len(rig.spawned) == 1


async def test_controller_unplayable_is_an_error_frame_with_the_room():
    from tests.test_control import Env
    env = Env()
    await env.ctl.unplayable("ytm:track:abc", "ROOM1")
    assert env.sent[-1] == {"type": "error", "code": "unplayable", "message": "cannot resolve ytm:track:abc",
                            "room": "ROOM1"}
