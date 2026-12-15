"""Pure timeline, drift and volume maths."""
from __future__ import annotations

from statistics import median

import numpy as np

DRIFT_RESTART_MS = 300


def target_position(playing: bool, position_ms: int, at_ms: int, server_now_ms: int) -> int:
    """The same formula every renderer uses: position + (serverNow - at) while playing."""
    pos = position_ms + (server_now_ms - at_ms) if playing else position_ms
    return max(pos, 0)


def needs_restart(room_ms: int, pipe_ms: int, threshold_ms: int = DRIFT_RESTART_MS) -> bool:
    """Restart the pipe only when it is MORE than `threshold_ms` away from the room (either direction)."""
    return abs(pipe_ms - room_ms) > threshold_ms


def drift_ms(room_ms: int, pipe_ms: int) -> int:
    """Positive: the pipe is ahead of the room."""
    return pipe_ms - room_ms


def volume_to_gain(percent: float) -> float:
    """Linear map 0..100 -> 0.0..1.0, clamped. (Default volume 80 -> 0.8.)"""
    return min(max(float(percent), 0.0), 100.0) / 100.0


def apply_gain(frame: bytes, gain: float) -> bytes:
    """Scale an s16le buffer by a linear gain in float32, clip, convert back."""
    if gain >= 1.0 or not frame:
        return frame
    if gain <= 0.0:
        return bytes(len(frame))
    pcm = np.frombuffer(frame, dtype="<i2").astype(np.float32) * np.float32(gain)
    return np.clip(np.rint(pcm), -32768, 32767).astype("<i2").tobytes()


class ClockSync:
    """serverNow = localNow + offset. Seeded from a state's serverTime, refined by ping/pong (median of 5)."""

    def __init__(self):
        self.offset_ms = 0
        self._samples: list[int] = []

    def seed(self, server_time_ms: int, local_ms: int) -> None:
        if not self._samples:
            self.offset_ms = max(self.offset_ms, server_time_ms - local_ms)

    def sample(self, t0_local_ms: int, server_time_ms: int, now_local_ms: int, arrived_local_ms: int | None = None) -> None:
        rtt = max((arrived_local_ms if arrived_local_ms is not None else now_local_ms) - t0_local_ms, 0)
        self._samples = (self._samples + [server_time_ms - (t0_local_ms + rtt // 2)])[-5:]
        self.offset_ms = int(median(self._samples))

    def server_now(self, local_ms: int) -> int:
        return local_ms + self.offset_ms
