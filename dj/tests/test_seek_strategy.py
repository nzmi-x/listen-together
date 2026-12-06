"""Input-seek-first, output-seek-fallback, and catching up after a (slow) start."""
import pytest

from dj.follower import FAST_SEEK_WINDOW_MS, STARTUP_TIMEOUT_MS
from tests.conftest import Rig, T1, ss_of


def sync_pipes(rig):
    """FakePipe positions are static: make the live pipe play perfectly in time with the room."""
    if rig.f.pipe is not None:
        rig.f.pipe.position_ms = rig.f.target_ms()


def url_of(p):
    return p.args[p.args.index("-i") + 1]


async def playing_at(rig, pos=40_000):
    await rig.f.on_message(rig.state(queue=[T1], playing=True, pos=pos))


def test_startup_watchdog_is_20_seconds():
    assert STARTUP_TIMEOUT_MS == 20_000 and FAST_SEEK_WINDOW_MS == 1_500


# ---- the fix: a 0-byte input seek triggers exactly one respawn, with an output seek -------------------------------------
async def test_zero_byte_input_seek_triggers_exactly_one_respawn_with_output_seek():
    rig = Rig()
    await playing_at(rig, 40_000)
    first = rig.spawned[0]
    assert rig.seeks == ["input"] and ss_of(first.args) == "40"       # fast attempt: -ss before -i
    first.has_audio, first.started = False, False                      # the Qobuz case: zero bytes, no error
    rig.clock.t += FAST_SEEK_WINDOW_MS - 1
    await rig.f.tick()
    assert len(rig.spawned) == 1 and not first.stopped                 # still inside the 1.5 s window
    rig.clock.t += 1
    await rig.f.tick()
    assert len(rig.spawned) == 2 and first.stopped                     # exactly one respawn...
    assert rig.seeks == ["input", "output"]                            # ...with -ss AFTER -i
    assert ss_of(rig.spawned[1].args) == "41.5"                        # at the room position NOW (40 s + 1.5 s)
    assert url_of(rig.spawned[1]) == url_of(first)
    for _ in range(10):                                                # the fallback pipe is not second-guessed
        rig.clock.t += 400
        sync_pipes(rig)
        await rig.f.tick()
    assert len(rig.spawned) == 2


async def test_input_seek_that_delivers_in_time_is_kept():
    rig = Rig()
    await playing_at(rig, 40_000)
    rig.clock.t += 800
    await rig.f.tick()                                                 # FakePipe has audio at once
    rig.clock.t += 5_000
    sync_pipes(rig)
    await rig.f.tick()
    assert len(rig.spawned) == 1 and rig.seeks == ["input"] and not rig.spawned[0].stopped


async def test_input_seek_process_that_dies_without_output_falls_back_immediately():
    rig = Rig()
    await playing_at(rig, 40_000)
    p = rig.spawned[0]
    p.has_audio = p.started = False
    p.alive = False
    rig.clock.t += 100
    await rig.f.tick()
    assert rig.seeks == ["input", "output"] and p.stopped


async def test_a_host_that_starved_on_input_seek_goes_straight_to_output_seek_next_time():
    rig = Rig()
    await playing_at(rig, 40_000)
    rig.spawned[0].has_audio = rig.spawned[0].started = False
    rig.clock.t += FAST_SEEK_WINDOW_MS
    await rig.f.tick()
    assert rig.seeks == ["input", "output"]
    await rig.f.on_message(rig.timeline(True, 120_000))                # another seek on the same CDN host
    assert rig.seeks == ["input", "output", "output"] and ss_of(rig.spawned[2].args) == "120"
    await rig.f.on_message(rig.track_msg(T1))                          # track start: no seek at all
    assert rig.seeks[-1] is None and len(rig.spawned) == 4


async def test_a_host_where_input_seek_works_keeps_using_it():
    rig = Rig()
    await playing_at(rig, 40_000)
    await rig.f.tick()                                                 # has audio -> input seek marked as working
    await rig.f.on_message(rig.timeline(True, 90_000))
    assert rig.seeks == ["input", "input"] and len(rig.spawned) == 2


async def test_start_at_zero_never_uses_the_fast_path():
    rig = Rig()
    await rig.f.on_message(rig.track_msg(T1))
    assert rig.seeks == [None] and rig.f._fast is None
    rig.clock.t += 5_000
    sync_pipes(rig)
    await rig.f.tick()
    assert len(rig.spawned) == 1


async def test_the_fallback_is_per_restart_so_a_new_seek_cancels_a_pending_fast_attempt():
    rig = Rig()
    await playing_at(rig, 40_000)
    await rig.f.on_message(rig.timeline(False, 50_000))                # paused before the window ended
    rig.clock.t += 5_000
    await rig.f.tick()
    assert len(rig.spawned) == 1 and rig.f.pipe is None


async def test_strategy_is_logged(caplog):
    caplog.set_level("INFO")
    rig = Rig()
    await playing_at(rig, 40_000)
    await rig.f.tick()
    msgs = " | ".join(r.getMessage() for r in caplog.records)
    assert "strategy=input" in msgs and "input seek works" in msgs and "first_frame_at=400ms" in msgs
    caplog.clear()
    rig2 = Rig()
    await playing_at(rig2, 40_000)
    rig2.spawned[0].has_audio = rig2.spawned[0].started = False
    rig2.clock.t += FAST_SEEK_WINDOW_MS
    await rig2.f.tick()
    msgs = " | ".join(r.getMessage() for r in caplog.records)
    assert "respawning with output seek" in msgs and "respawned track=mono:1 start=41500ms strategy=output" in msgs


# ---- catching up: no lead guessing, no restart loop on slow starts ---------------------------------------------------------------
async def test_slow_start_is_caught_up_by_skipping_buffered_audio_not_by_restarting():
    rig = Rig()
    await playing_at(rig, 120_000)
    p = rig.spawned[0]
    p.aligned, p.started = False, False
    p.buffered_frames = 50                                             # 1 s ready; ffmpeg took 6.45 s to get there
    rig.clock.t += 6_450
    ticks = 0
    while not p.aligned:
        ticks += 1
        assert ticks < 20
        await rig.f.tick()
        p.buffered_frames = 50                                         # ffmpeg refills much faster than real time
        rig.clock.t += 250
    assert len(rig.spawned) == 1                                       # never restarted
    assert abs(p.position_ms - rig.f.target_ms()) <= 300 + 250        # within a tick of the room
    assert sum(p.skipped) * 20 >= 6_000


async def test_pipe_ahead_of_the_room_holds_silent_instead_of_restarting():
    rig = Rig()
    await playing_at(rig, 10_000)
    p = rig.spawned[0]
    p.aligned = False
    p.position_ms = rig.f.target_ms() + 2_000
    for _ in range(5):
        await rig.f.tick()
    assert not p.aligned and len(rig.spawned) == 1 and p.skipped == []
    rig.clock.t += 1_800                                               # the room catches up to within 300 ms
    await rig.f.tick()
    assert p.aligned


async def test_aligned_pipe_that_fell_behind_skips_buffered_audio_instead_of_restarting():
    rig = Rig()
    await playing_at(rig, 10_000)
    rig.clock.t += 4_000
    p = rig.spawned[0]
    p.position_ms = rig.f.target_ms() - 500                            # 500 ms behind, audio already buffered
    p.buffered_frames = 50
    await rig.f.tick()
    assert len(rig.spawned) == 1 and p.skipped == [25]
    p.position_ms = rig.f.target_ms() - 500
    p.buffered_frames = 3                                              # nothing buffered to skip into -> restart
    rig.clock.t += 5_000
    p.position_ms = rig.f.target_ms() - 500
    await rig.f.tick()
    assert len(rig.spawned) == 2
