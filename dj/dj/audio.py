"""discord.py audio source: pulls 20 ms frames from the follower's current pipe, silence otherwise."""
from __future__ import annotations

import discord

from .ffmpeg import FRAME_BYTES
from .follower import Follower
from .timeline import apply_gain

SILENCE = bytes(FRAME_BYTES)


class RoomAudio(discord.AudioSource):
    def __init__(self, follower: Follower):
        self.follower = follower

    def read(self) -> bytes:
        pipe = self.follower.pipe
        frame = pipe.read_frame() if pipe is not None else None
        if frame is None:
            return SILENCE  # keep the voice player alive between tracks / while paused / while buffering
        return apply_gain(frame, self.follower.gain)

    def is_opus(self) -> bool:
        return False
