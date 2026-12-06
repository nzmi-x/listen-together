"""ffmpeg subprocess -> ring buffer. One instance per (re)start."""
from __future__ import annotations

import logging
import subprocess
import threading
import time

from .branding import LOG_TAG
from .ffmpeg import FRAME_BYTES, FRAME_MS
from .ring import RingBuffer

log = logging.getLogger(f"{LOG_TAG}.pipe")


class FFmpegPipe:
    def __init__(self, args: list[str], start_ms: int):
        self.start_ms = start_ms
        self.delivered = 0            # frames consumed by the voice thread or skipped to catch up
        self.aligned = False          # the audio source stays silent until the follower has caught up
        self.spawned_at = time.monotonic()
        self.first_frame_after_ms: int | None = None   # spawn -> first decoded frame in the ring
        self.ring = RingBuffer()
        self._pos_lock = threading.Lock()
        self.stderr_tail = ""
        self._stop = threading.Event()
        self._eof = threading.Event()
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._read, daemon=True, name="dj-ffmpeg-out").start()
        threading.Thread(target=self._drain_err, daemon=True, name="dj-ffmpeg-err").start()

    def _read_frame_bytes(self) -> bytes:
        """Exactly one frame (the pipe is unbuffered, so a single read() may return less); short only at EOF."""
        out = b""
        while len(out) < FRAME_BYTES:
            chunk = self.proc.stdout.read(FRAME_BYTES - len(out))  # type: ignore[union-attr]
            if not chunk:
                break
            out += chunk
        return out

    def _read(self) -> None:
        try:
            while not self._stop.is_set():
                buf = self._read_frame_bytes()
                if not buf:
                    break
                if len(buf) < FRAME_BYTES:
                    buf += bytes(FRAME_BYTES - len(buf))
                while not self.ring.push(buf):
                    if self._stop.wait(0.005):
                        return
                if self.first_frame_after_ms is None:
                    self.first_frame_after_ms = int((time.monotonic() - self.spawned_at) * 1000)
        except (OSError, ValueError):
            pass
        finally:
            self._eof.set()

    def _drain_err(self) -> None:
        try:
            for line in self.proc.stderr:  # type: ignore[union-attr]
                self.stderr_tail = line.decode("utf-8", "replace").strip()[-300:] or self.stderr_tail
        except (OSError, ValueError):
            pass

    # ---- Pipe interface used by the follower / audio source ----
    @property
    def position_ms(self) -> int:
        return self.start_ms + self.delivered * FRAME_MS

    @property
    def started(self) -> bool:
        return self.delivered > 0

    @property
    def has_audio(self) -> bool:
        """ffmpeg has produced at least one frame (it may not have been consumed yet)."""
        return self.delivered > 0 or len(self.ring) > 0

    @property
    def buffered_frames(self) -> int:
        return len(self.ring)

    @property
    def alive(self) -> bool:
        return not (self._eof.is_set() and len(self.ring) == 0)

    def read_frame(self) -> bytes | None:
        f = self.ring.pop()
        if f is not None:
            with self._pos_lock:
                self.delivered += 1
        return f

    def skip(self, frames: int) -> int:
        """Drop up to `frames` buffered frames to catch up to the room (ffmpeg runs faster than real time)."""
        n = 0
        while n < frames and self.ring.pop() is not None:
            n += 1
        with self._pos_lock:
            self.delivered += n
        return n

    def stop(self) -> None:
        self._stop.set()
        try:
            self.proc.kill()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("ffmpeg did not exit after kill")
        self.ring.clear()
