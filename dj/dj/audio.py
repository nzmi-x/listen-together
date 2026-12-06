"""discord.py audio source: pulls 20 ms frames from the follower's current pipe, silence otherwise."""
from __future__ import annotations

import discord

from .ffmpeg import FRAME_BYTES
from .follower import Follower
from .timeline import apply_gain

SILENCE = bytes(FRAME_BYTES)


class RoomAudio(discord.AudioSource):
    """`source` is a Follower, or anything with a `.follower` that may change (or be None) while the voice client
    keeps playing, as when the bot switches rooms: silence whenever there is no follower."""

    def __init__(self, source):
        self.source = source

    @property
    def follower(self) -> Follower | None:
        return getattr(self.source, "follower", self.source)

    def read(self) -> bytes:
        f = self.follower
        if f is None:
            return SILENCE
        pipe = f.pipe
        # Silent (and nothing consumed) until the follower has skipped the buffer up to the room position.
        frame = pipe.read_frame() if pipe is not None and pipe.aligned else None
        if frame is None:
            return SILENCE  # keep the voice player alive between tracks / while paused / while buffering
        return apply_gain(frame, f.gain)

    def is_opus(self) -> bool:
        return False
