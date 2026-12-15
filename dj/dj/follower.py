"""Follows one Listen Together room: owns the room model and decides when ffmpeg (re)starts.

No Discord, no network, no subprocess here: stream resolution, process spawning and the clock are injected,
so every decision (one restart per track/seek/resume, drift > 300 ms, retries) is unit-testable.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .branding import LOG_TAG
from .ffmpeg import build_args
from .timeline import (ClockSync, DRIFT_RESTART_MS, drift_ms, needs_restart, target_position,
                       volume_to_gain)

log = logging.getLogger(f"{LOG_TAG}.follower")

DEFAULT_VOLUME = 80
RESOLVE_TTL_MS = 5 * 60_000   # reuse a resolved URL for seeks/resumes inside this window
RESTART_COOLDOWN_MS = 3_000   # drift-triggered restarts at most this often
STARTUP_TIMEOUT_MS = 20_000   # no first audio frame by then: start over (a deep output seek can take 6 s+)
FAST_SEEK_WINDOW_MS = 1_500   # an input (Range) seek must deliver a frame this fast, else output seek
ALIGN_DONE_MS = 40            # close enough to the room to start playing (two frames)
ALIGN_AHEAD_MS = 300          # pipe further ahead than this: hold silent until the room catches up
RETRY_EVERY_MS = 10_000
MAX_RETRIES = 3
END_SLACK_MS = 1_500
LOG_EVERY_MS = 5_000


@dataclass
class Stream:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    format: str | None = None


Resolve = Callable[..., Awaitable[Stream]]  # (key) or (key, hint): hints are optional
Spawn = Callable[[list[str], int], object]  # (ffmpeg args, start_ms) -> pipe


@dataclass
class _FastSeek:
    pipe: object
    since: int
    host: str


def fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "?:??"
    s = max(ms, 0) // 1000
    return f"{s // 60}:{s % 60:02d}"


class Follower:
    def __init__(self, resolve: Resolve, spawn: Spawn, clock_ms: Callable[[], int], *,
                 volume: int = DEFAULT_VOLUME):
        self.resolve, self.spawn, self.clock = resolve, spawn, clock_ms
        self.volume = volume
        self.muted = False          # gain 0 while True; the pipe keeps being consumed, so the position is not lost
        self.active = True          # False: keep tracking the room but produce no audio (bot.stop)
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
        self.on_unplayable: Callable[[str], Awaitable[None]] | None = None  # called once per key whose budget runs out
        self._tasks: set = set()
        self._last_restart = 0
        self._last_log = 0
        self._finished = False
        self.strategy = "start"                      # how the current pipe seeks: start | input | output
        self._fast: _FastSeek | None = None          # a time-boxed input-seek attempt in flight
        self._seek_modes: dict[str, str] = {}        # stream host -> "input" works | "output" only
        self._first_noted = False
        self.spawns = 0

    # ---- derived ---------------------------------------------------------------------
    @property
    def gain(self) -> float:
        return 0.0 if self.muted else volume_to_gain(self.volume)

    async def set_active(self, on: bool) -> None:
        """Start/stop producing audio. The room model stays current either way, so start resumes at the right spot."""
        was_active = self.active
        self.active = on
        if not on:
            self._stop_pipe("inactive")
        elif was_active and self.pipe is not None and self.pipe.alive:
            return  # already producing audio: a duplicate set_active(True) must not restart the pipe
        elif self.playing and self.current is not None:
            await self._restart("start")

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
    async def on_message(self, msg: dict, arrived_ms: int | None = None) -> None:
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
                self.sync.sample(int(msg["t0"]), msg["serverTime"], self.clock(), arrived_local_ms=arrived_ms)
        elif t == "error":
            log.warning("room error code=%s message=%s", msg.get("code"), msg.get("message"))

    async def _on_state(self, m: dict) -> None:
        self.sync.seed(m["serverTime"], self.clock())
        old_key = (self.current or {}).get("key")
        self.queue, self.index = list(m.get("queue") or []), int(m.get("index") or 0)
        self.playing, self.pos_ms, self.at_ms = bool(m["playing"]), int(m["positionMs"]), int(m["at"])
        self.current = self.queue[self.index] if 0 <= self.index < len(self.queue) else None
        new_key = (self.current or {}).get("key")
        if old_key and new_key != old_key:
            self._fails.pop(old_key, None)  # key changed between states: the old key's budget must not linger
        self._log("state", m.get("hostName"))
        if not self.playing or self.current is None:
            self._stop_pipe("state: not playing")
            return
        key = self.current["key"]
        if self.pipe is None or self.loaded_key != key:
            dur = self.current.get("durationMs")
            finished_skip = self._finished and self.loaded_key == key and \
                (not dur or self.target_ms() >= dur - END_SLACK_MS)
            if not finished_skip:  # seek-back/repeat: target moved back inside the track -> restart
                await self._restart("state")
        elif self.pipe.started and self.pipe.aligned and needs_restart(self.target_ms(), self.pipe.position_ms) \
                and self.clock() - self._last_restart >= RESTART_COOLDOWN_MS:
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
        self._fast = None
        if self.pipe is not None:
            log.info("pipe stopped (%s)", why)
            try:
                self.pipe.stop()
            except Exception:
                log.exception("stopping pipe failed")
        self.pipe = None

    async def _stream_for(self, key: str, hint: dict | None = None) -> Stream:
        hit = self._streams.get(key)
        if hit and self.clock() - hit[1] < RESOLVE_TTL_MS:
            return hit[0]
        s = await self._resolve(key, hint)
        self._streams[key] = (s, self.clock())
        return s

    async def _resolve(self, key: str, hint: dict | None) -> Stream:
        """Resolve with the track's title/artist/duration hints when the resolver accepts them
        (origin matches spotify/foreign keys from hints); plain (key) resolvers keep working."""
        if hint is not None:
            try:
                params = inspect.signature(self.resolve).parameters
            except (TypeError, ValueError):
                params = {}
            if "hint" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return await self.resolve(key, hint)
        return await self.resolve(key)

    def _fail(self, key: str) -> None:
        n, _ = self._fails.get(key, (0, 0))
        self._fails[key] = (n + 1, self.clock())
        self._streams.pop(key, None)
        if n + 1 == MAX_RETRIES:
            log.warning("giving up on key=%s after %d failed attempts; idle until the room changes track",
                        key, MAX_RETRIES)
            if self.on_unplayable is not None:
                t = asyncio.get_running_loop().create_task(self._report_unplayable(key))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)

    async def _report_unplayable(self, key: str) -> None:
        try:
            await self.on_unplayable(key)
        except Exception:
            log.exception("could not report unplayable key=%s", key)

    async def _restart(self, reason: str) -> None:
        """Stop the pipe and start a new one at the room position. At most one spawn per call."""
        self._stop_pipe(f"restart: {reason}")
        if not self.active:
            return
        gen = self._gen
        cur = self.current
        if not (self.playing and cur):
            return
        key = cur["key"]
        if self._fails.get(key, (0, 0))[0] >= MAX_RETRIES:  # budget spent: only a new track event resets it
            return
        self._finished = False
        self._last_restart = self.clock()
        try:
            stream = await self._stream_for(key, cur)
        except Exception as e:  # bad key, origin down, non-FLAC 502 ...: skip, keep following the room
            log.warning("resolve failed key=%s err=%s: skipping", key, e)
            self._fail(key)
            return
        if gen != self._gen:  # a newer event took over while we were resolving
            return
        start = self.target_ms()
        dur = cur.get("durationMs")
        if dur and start >= dur:
            log.info("restart skipped: start %s >= duration %s (track over)", fmt_ms(start), fmt_ms(dur))
            self._finished = True
            return
        host = urlsplit(stream.url).netloc
        # A seek first tries the fast input (Range) seek unless this host is known to starve on it.
        mode = "start" if start <= 0 else ("output" if self._seek_modes.get(host) == "output" else "input")
        if not self._spawn(key, stream, start, mode, host):
            return
        log.info("restart reason=%s track=%s start=%dms strategy=%s", reason, key, start, mode)

    def _spawn(self, key: str, stream: Stream, start: int, mode: str, host: str) -> bool:
        try:
            args = build_args(stream.url, stream.headers, start, seek="input" if mode == "input" else "output")
            self.pipe = self.spawn(args, start)
        except Exception as e:  # ffmpeg missing, bad URL scheme ...
            log.warning("spawn failed key=%s err=%s: skipping", key, e)
            self._fail(key)
            self.pipe = None
            return False
        self.loaded_key, self.strategy, self._first_noted = key, mode, False
        self._last_restart = self.clock()
        self._fast = _FastSeek(self.pipe, self.clock(), host) if mode == "input" else None
        self.spawns += 1
        return True

    async def _fallback_to_output_seek(self, why: str) -> None:
        """The input seek delivered nothing: kill it and respawn ONCE with an output seek."""
        fs, cur = self._fast, self.current
        self._fast = None
        if fs is None or cur is None:
            return
        self._seek_modes[fs.host] = "output"
        log.warning("input seek %s on host=%s: respawning with output seek", why, fs.host)
        self._stop_pipe("input seek starved")
        stream = self._streams.get(cur["key"])
        if stream is None:  # resolve cache was dropped meanwhile: do a normal restart
            await self._restart("seek-fallback")
            return
        start = self.target_ms()
        dur = cur.get("durationMs")
        if dur and start >= dur:
            self._finished = True
            return
        self._last_restart = self.clock()
        if self._spawn(cur["key"], stream[0], start, "output", fs.host):
            log.info("respawned track=%s start=%dms strategy=output", cur["key"], start)

    def _align(self, p) -> None:
        """Catch the pipe up to the room. ffmpeg runs faster than real time, so after any start the buffer
        is AHEAD of nothing: it holds audio from `start`, while the room has moved on. Skip that audio."""
        if self.sync.server_now(self.clock()) < self.at_ms:
            return  # 350ms play-lead: the room has not reached the anchor yet; do not start early
        behind = self.target_ms() - p.position_ms
        if behind > ALIGN_DONE_MS:
            skipped = p.skip(min(behind // 20, p.buffered_frames))
            behind -= skipped * 20
        if behind <= ALIGN_DONE_MS and behind >= -ALIGN_AHEAD_MS:
            p.aligned = True
            log.info("aligned track=%s position=%dms target=%dms strategy=%s", (self.current or {}).get("key"),
                     p.position_ms, self.target_ms(), self.strategy)

    async def tick(self) -> None:
        """Called ~4x a second: fast-seek fallback, catching up, drift control, end of track, retries."""
        if not (self.active and self.playing and self.current):
            return
        now, key, p = self.clock(), self.current["key"], self.pipe
        if p is None:
            n, last = self._fails.get(key, (0, 0))
            if not self._finished and 0 < n < MAX_RETRIES and now - last >= RETRY_EVERY_MS:
                await self._restart("retry")
            return
        fs = self._fast
        if fs is not None and fs.pipe is p:
            if p.has_audio:
                self._seek_modes[fs.host] = "input"
                self._fast = None
                log.info("input seek works on host=%s", fs.host)
            elif now - fs.since >= FAST_SEEK_WINDOW_MS:
                await self._fallback_to_output_seek(f"delivered no frame in {FAST_SEEK_WINDOW_MS}ms")
                return
            elif not p.alive:
                await self._fallback_to_output_seek("exited without output")
                return
        if p.has_audio and not self._first_noted:
            self._first_noted = True
            log.info("first_frame_at=%sms track=%s strategy=%s", getattr(p, "first_frame_after_ms", None), key,
                     self.strategy)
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
        if not p.has_audio:
            if now - self._last_restart > STARTUP_TIMEOUT_MS:
                log.warning("no audio %ds after start track=%s strategy=%s: restarting", STARTUP_TIMEOUT_MS // 1000,
                            key, self.strategy)
                self._fail(key)
                await self._restart("startup-timeout")
            return
        if not p.aligned:
            self._align(p)
            return
        target = self.target_ms()
        d = drift_ms(target, p.position_ms)
        if needs_restart(target, p.position_ms):
            if d < 0 and p.buffered_frames * 20 >= -d:  # behind but the audio is already buffered: just skip
                p.skip(-d // 20)
                log.info("drift %+dms: skipped ahead", d)
            elif now - self._last_restart >= RESTART_COOLDOWN_MS:
                log.warning("drift %+dms exceeds %dms", d, DRIFT_RESTART_MS)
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
