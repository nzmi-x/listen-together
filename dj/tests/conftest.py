import asyncio
import json

import pytest

from dj.follower import Follower, Stream


class Clock:
    def __init__(self, t=1_000_000):
        self.t = t

    def __call__(self):
        return self.t


class FakePipe:
    def __init__(self, args, start_ms):
        self.args, self.start_ms = args, start_ms
        self.position_ms = start_ms
        self.started = True          # frames consumed
        self.has_audio = True        # frames produced by ffmpeg
        self.aligned = True
        self.buffered_frames = 0
        self.skipped: list[int] = []
        self.alive = True
        self.stopped = False
        self.first_frame_after_ms = 400
        self.stderr_tail = "boom"

    def skip(self, frames):
        n = min(frames, self.buffered_frames)
        self.buffered_frames -= n
        self.position_ms += 20 * n
        self.skipped.append(n)
        self.started = self.started or n > 0
        return n

    def stop(self):
        self.stopped = True
        self.alive = False


def ss_of(args):
    return args[args.index("-ss") + 1] if "-ss" in args else None


class Rig:
    """A follower wired to fakes: records every resolve and every ffmpeg spawn."""

    def __init__(self, resolve_error=None, spawn_error=None):
        self.clock = Clock()
        self.resolves: list[str] = []
        self.spawned: list[FakePipe] = []
        self.resolve_error, self.spawn_error = resolve_error, spawn_error
        self.gate: asyncio.Event | None = None
        self.f = Follower(self._resolve, self._spawn, self.clock)
        self.f.room_code = "BCDFGH"

    async def _resolve(self, key):
        self.resolves.append(key)
        if self.gate is not None:
            await self.gate.wait()
        if self.resolve_error:
            raise self.resolve_error
        return Stream(url=f"https://cdn.example/{key.replace(':', '_')}.flac", headers={"X-T": "1"}, format="flac")

    def _spawn(self, args, start_ms):
        if self.spawn_error:
            raise self.spawn_error
        p = FakePipe(args, start_ms)
        self.spawned.append(p)
        return p

    @property
    def ss(self):
        return [ss_of(p.args) for p in self.spawned]

    @property
    def seeks(self):
        """Per spawn: None (no seek), 'input' (-ss before -i) or 'output' (-ss after -i)."""
        return [None if "-ss" not in p.args else ("input" if p.args.index("-ss") < p.args.index("-i") else "output")
                for p in self.spawned]

    # message helpers (server time == local time unless a test sets an offset)
    def state(self, queue=(), index=0, playing=False, pos=0, at=None, server_time=None):
        now = self.clock()
        return {"type": "state", "queue": list(queue), "index": index, "playing": playing, "positionMs": pos,
                "at": now if at is None else at, "serverTime": now if server_time is None else server_time,
                "hostId": "h", "members": [], "you": "me", "name": "N", "hostName": "N"}

    def track_msg(self, track, index=0):
        return {"type": "track", "track": track, "index": index, "at": self.clock()}

    def timeline(self, playing, pos):
        return {"type": "timeline", "playing": playing, "positionMs": pos, "at": self.clock()}


T1 = {"key": "mono:1", "title": "Weird Fishes", "artist": "Radiohead", "durationMs": 300_000}
T2 = {"key": "qobuz:2", "title": "Lift", "artist": "Radiohead", "durationMs": 240_000}


@pytest.fixture
def rig():
    return Rig()


class FakeWS:
    """Async-iterable websocket double. `incoming` frames are delivered in order, then the socket closes."""

    def __init__(self, incoming, hook=None):
        self.incoming, self.sent, self.hook = list(incoming), [], hook

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for raw in self.incoming:
            if callable(raw):  # a step between frames (advance the fake clock, inspect state, ...)
                raw()
                continue
            yield raw if isinstance(raw, str) else json.dumps(raw)
