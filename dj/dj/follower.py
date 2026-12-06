"""Follows one Listen Together room: owns the room model and decides when ffmpeg (re)starts.

No Discord, no network, no subprocess here: stream resolution, process spawning and the clock are injected,
so every decision (one restart per track/seek/resume, drift > 300 ms, retries) is unit-testable.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .branding import LOG_TAG
from .ffmpeg import build_args
from .timeline import (ClockSync, DRIFT_RESTART_MS, drift_ms, needs_restart, target_position,
                       volume_to_gain)

log = logging.getLogger(f"{LOG_TAG}.follower")

DEFAULT_VOLUME = 80
RESOLVE_TTL_MS = 5 * 60_000   # reuse a resolved URL for seeks/resumes inside this window
RESTART_COOLDOWN_MS = 3_000   # drift-triggered restarts at most this often
STARTUP_TIMEOUT_MS = 10_000   # no first audio frame by then: start over
RETRY_EVERY_MS = 10_000
MAX_RETRIES = 3
END_SLACK_MS = 1_500
LOG_EVERY_MS = 5_000


@dataclass
class Stream:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    format: str | None = None


Resolve = Callable[[str], Awaitable[Stream]]
Spawn = Callable[[list[str], int], object]  # (ffmpeg args, start_ms) -> pipe


def fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "?:??"
    s = max(ms, 0) // 1000
    return f"{s // 60}:{s % 60:02d}"


class Follower:
    def __init__(self, resolve: Resolve, spawn: Spawn, clock_ms: Callable[[], int], *,
                 lead_ms: int = 600, volume: int = DEFAULT_VOLUME):
        self.resolve, self.spawn, self.clock = resolve, spawn, clock_ms
        self.lead_ms = lead_ms          # expected ffmpeg start-up latency; learned from real starts
        self.volume = volume
        self.sync = ClockSync()
        self.room_code = ""
        # room model
        self.queue: list[dict] = []
        self.index = 0
        self.current: dict | None = None
        self.playing = False
        self.pos_ms = 0
        self.at_ms = 0
        # pipe
        self.pipe = None
        self.loaded_key: str | None = None
        self.restarts = 0
        self._gen = 0
        self._streams: dict[str, tuple[Stream, int]] = {}
        self._fails: dict[str, tuple[int, int]] = {}
        self._last_restart = 0
        self._last_log = 0
        self._lead_learned = False
        self._finished = False

    # ---- derived ---------------------------------------------------------------------
    @property
    def gain(self) -> float:
        return volume_to_gain(self.volume)

    def target_ms(self) -> int:
        t = target_position(self.playing, self.pos_ms, self.at_ms, self.sync.server_now(self.clock()))
        dur = (self.current or {}).get("durationMs")
        return min(t, dur) if dur else t

    def now_text(self) -> str:
        c = self.current
        if c is None:
            return f"Room {self.room_code}: nothing playing."
        who = f"{c['artist']} — " if c.get("artist") else ""
        dur = c.get("durationMs")
        state = "playing" if self.playing else "paused"
        return (f"**{who}{c.get('title') or c['key']}** [{fmt_ms(self.target_ms())}"
                f"{' / ' + fmt_ms(dur) if dur else ''}] ({state}) — room {self.room_code}")

    # ---- room events -----------------------------------------------------------------
    async def on_message(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "state":
            await self._on_state(msg)
        elif t == "track":
            await self._on_track(msg)
        elif t == "timeline":
            await self._on_timeline(msg)
        elif t == "queue":
            self.queue = list(msg.get("queue") or [])
        elif t == "pong":
            if isinstance(msg.get("t0"), (int, float)) and isinstance(msg.get("serverTime"), int):
                self.sync.sample(int(msg["t0"]), msg["serverTime"], self.clock())
        elif t == "error":
            log.warning("room error code=%s message=%s", msg.get("code"), msg.get("message"))

    async def _on_state(self, m: dict) -> None:
        self.sync.seed(m["serverTime"], self.clock())
        self.queue, self.index = list(m.get("queue") or []), int(m.get("index") or 0)
        self.playing, self.pos_ms, self.at_ms = bool(m["playing"]), int(m["positionMs"]), int(m["at"])
        self.current = self.queue[self.index] if 0 <= self.index < len(self.queue) else None
        self._log("state", m.get("hostName"))
        if not self.playing or self.current is None:
            self._stop_pipe("state: not playing")
            return
        key = self.current["key"]
        if self.pipe is None or self.loaded_key != key:
            if not (self._finished and self.loaded_key == key):
                await self._restart("state")
        elif self.pipe.started and needs_restart(self.target_ms(), self.pipe.position_ms):
            await self._restart("state-drift")

    async def _on_track(self, m: dict) -> None:
        self.current, self.index = m["track"], int(m.get("index") or 0)
        self.playing, self.pos_ms, self.at_ms = True, 0, int(m["at"])
        self._fails.pop(self.current["key"], None)
        self._log("track")
        await self._restart("track")

    async def _on_timeline(self, m: dict) -> None:
        was_playing = self.playing
        self.playing, self.pos_ms, self.at_ms = bool(m["playing"]), int(m["positionMs"]), int(m["at"])
        self._log("timeline")
        if not self.playing:
            self._stop_pipe("pause: holding position")
            return
        if self.current is not None:
            await self._restart("seek" if was_playing else "resume")

    # ---- pipe control ------------------------------------------------------------------
    def _stop_pipe(self, why: str) -> None:
        self._gen += 1  # also cancels any restart that is still resolving
        if self.pipe is not None:
            log.info("pipe stopped (%s)", why)
            try:
                self.pipe.stop()
            except Exception:
                log.exception("stopping pipe failed")
        self.pipe = None

    async def _stream_for(self, key: str) -> Stream:
        hit = self._streams.get(key)
        if hit and self.clock() - hit[1] < RESOLVE_TTL_MS:
            return hit[0]
        s = await self.resolve(key)
        self._streams[key] = (s, self.clock())
        return s

    def _fail(self, key: str) -> None:
        n, _ = self._fails.get(key, (0, 0))
        self._fails[key] = (n + 1, self.clock())
        self._streams.pop(key, None)

    async def _restart(self, reason: str) -> None:
        """Stop the pipe and start a new one at the room position. At most one spawn per call."""
        self._stop_pipe(f"restart: {reason}")
        gen = self._gen
        cur = self.current
        if not (self.playing and cur):
            return
        key = cur["key"]
        self._finished = False
        self._last_restart = self.clock()
        try:
            stream = await self._stream_for(key)
        except Exception as e:  # bad key, origin down, non-FLAC 502 ...: skip, keep following the room
            log.warning("resolve failed key=%s err=%s: skipping", key, e)
            self._fail(key)
            return
        if gen != self._gen:  # a newer event took over while we were resolving
            return
        start = self.target_ms() + self.lead_ms
        dur = cur.get("durationMs")
        if dur and start >= dur:
            log.info("restart skipped: start %s >= duration %s (track over)", fmt_ms(start), fmt_ms(dur))
            self._finished = True
            return
        try:
            self.pipe = self.spawn(build_args(stream.url, stream.headers, start), start)
        except Exception as e:  # ffmpeg missing, bad URL scheme ...
            log.warning("spawn failed key=%s err=%s: skipping", key, e)
            self._fail(key)
            self.pipe = None
            return
        self.loaded_key = key
        self._lead_learned = False
        self.restarts += 1
        log.info("restart reason=%s track=%s start=%dms (target=%dms lead=%dms)", reason, key, start,
                 self.target_ms(), self.lead_ms)

    async def tick(self) -> None:
        """Called about once a second: drift control, end-of-track, retries, periodic journal line."""
        if not (self.playing and self.current):
            return
        now, key, p = self.clock(), self.current["key"], self.pipe
        if p is None:
            n, last = self._fails.get(key, (0, 0))
            if not self._finished and 0 < n < MAX_RETRIES and now - last >= RETRY_EVERY_MS:
                await self._restart("retry")
            return
        if not p.alive:
            dur = self.current.get("durationMs")
            if self._finished or (dur and dur - p.position_ms <= END_SLACK_MS):
                log.info("track ended track=%s pos=%s", key, fmt_ms(p.position_ms))
                self._stop_pipe("ended")
                self._finished = True
            else:
                log.warning("ffmpeg ended early track=%s pos=%s err=%s", key, fmt_ms(p.position_ms),
                            getattr(p, "stderr_tail", ""))
                self._fail(key)
                self._stop_pipe("died")
            return
        if not p.started:
            if now - self._last_restart > STARTUP_TIMEOUT_MS:
                log.warning("no audio %ds after start track=%s: restarting", STARTUP_TIMEOUT_MS // 1000, key)
                self._fail(key)
                await self._restart("startup-timeout")
            return
        if not self._lead_learned:  # learn the real start-up latency so restarts land on time
            self._lead_learned = True
            first = getattr(p, "first_frame_after_ms", None)
            if first is not None:
                self.lead_ms = min(int(0.5 * self.lead_ms + 0.5 * first), 3000)
        target = self.target_ms()
        if needs_restart(target, p.position_ms) and now - self._last_restart >= RESTART_COOLDOWN_MS:
            log.warning("drift %+dms exceeds %dms", drift_ms(target, p.position_ms), DRIFT_RESTART_MS)
            await self._restart("drift")
        elif now - self._last_log >= LOG_EVERY_MS:
            self._log("tick")

    def _log(self, what: str, extra=None) -> None:
        self._last_log = self.clock()
        p = self.pipe
        target = self.target_ms()
        d = f"{drift_ms(target, p.position_ms):+d}ms" if p is not None and p.started else "n/a"
        log.info("%s track=%s playing=%s position=%dms target=%dms drift=%s vol=%d%%", what,
                 (self.current or {}).get("key"), self.playing, self.pos_ms, target, d, self.volume)

    async def aclose(self) -> None:
        self._stop_pipe("closing")
