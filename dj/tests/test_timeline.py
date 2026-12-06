import numpy as np
import pytest

from dj.ffmpeg import FRAME_BYTES
from dj.ring import RingBuffer
from dj.timeline import (ClockSync, apply_gain, drift_ms, needs_restart, target_position, volume_to_gain)


# ---- drift decision ----------------------------------------------------------------------------
@pytest.mark.parametrize("room,pipe,restart", [
    (10_000, 10_000, False), (10_000, 10_300, False), (10_000, 9_700, False),   # exactly 300: leave it
    (10_000, 10_301, True), (10_000, 9_699, True), (10_000, 20_000, True), (10_000, 0, True)])
def test_drift_over_300ms_restarts_otherwise_leaves(room, pipe, restart):
    assert needs_restart(room, pipe) is restart


def test_drift_sign_positive_when_pipe_ahead():
    assert drift_ms(10_000, 10_250) == 250 and drift_ms(10_000, 9_800) == -200


# ---- volume ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("pct,gain", [(0, 0.0), (80, 0.8), (100, 1.0), (50, 0.5), (1, 0.01), (-10, 0.0), (250, 1.0)])
def test_volume_maps_linearly_and_clamps(pct, gain):
    assert volume_to_gain(pct) == pytest.approx(gain)


def frame(vals):
    a = np.zeros(FRAME_BYTES // 2, dtype="<i2")
    a[: len(vals)] = vals
    return a.tobytes()


def test_gain_scales_the_float_buffer_linearly():
    out = np.frombuffer(apply_gain(frame([10000, -10000, 32767, -32768, 1]), 0.5), dtype="<i2")
    assert list(out[:5]) == [5000, -5000, 16384, -16384, 0]  # 0.5 rounds half to even
    assert len(apply_gain(frame([1]), 0.3)) == FRAME_BYTES


def test_gain_one_is_untouched_zero_is_silence_and_never_clips():
    f = frame([123, -456, 32767])
    assert apply_gain(f, 1.0) is f and apply_gain(f, 2.0) is f
    assert apply_gain(f, 0.0) == bytes(FRAME_BYTES)
    out = np.frombuffer(apply_gain(frame([32767, -32768]), 0.999), dtype="<i2")
    assert out[0] <= 32767 and out[1] >= -32768


def test_default_volume_80_attenuates_by_exactly_point_8():
    out = np.frombuffer(apply_gain(frame([10000]), volume_to_gain(80)), dtype="<i2")
    assert out[0] == 8000


# ---- position / clock ------------------------------------------------------------------------------------
def test_target_position_formula():
    assert target_position(True, 5_000, 1_000, 4_000) == 8_000
    assert target_position(False, 5_000, 1_000, 99_000) == 5_000
    assert target_position(True, 0, 10, 0) == 0  # never negative


def test_clock_seed_then_pong_median_of_five():
    c = ClockSync()
    c.seed(1_000_500, 1_000_000)
    assert c.offset_ms == 500 and c.server_now(2_000_000) == 2_000_500
    for off in (500, 520, 480, 9_999, 505):  # one wild sample
        c.sample(t0_local_ms=1_000, server_time_ms=1_000 + off, now_local_ms=1_000)
    assert c.offset_ms == 505
    c.seed(0, 0)  # seeding is ignored once real samples exist
    assert c.offset_ms == 505


# ---- ring buffer -----------------------------------------------------------------------------------------------
def test_ring_buffer_is_fifo_and_bounded():
    r = RingBuffer(2)
    assert r.push(b"a") and r.push(b"b") and not r.push(b"c") and len(r) == 2
    assert r.pop() == b"a" and r.push(b"c") and r.pop() == b"b" and r.pop() == b"c" and r.pop() is None
    r.push(b"x")
    r.clear()
    assert len(r) == 0
