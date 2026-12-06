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
        self.delivered = 0
        self.spawned_at = time.monotonic()
        self.first_frame_after_ms: int | None = None
        self.ring = RingBuffer()
        self.stderr_tail = ""
        self._stop = threading.Event()
        self._eof = threading.Event()
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._read, daemon=True, name="dj-ffmpeg-out").start()
        threading.Thread(target=self._drain_err, daemon=True, name="dj-ffmpeg-err").start()

    def _read(self) -> None:
        try:
            while not self._stop.is_set():
                buf = self.proc.stdout.read(FRAME_BYTES)  # type: ignore[union-attr]
                if not buf:
                    break
                if len(buf) < FRAME_BYTES:
                    buf += bytes(FRAME_BYTES - len(buf))
                while not self.ring.push(buf):
                    if self._stop.wait(0.005):
                        return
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
    def alive(self) -> bool:
        return not (self._eof.is_set() and len(self.ring) == 0)

    def read_frame(self) -> bytes | None:
        f = self.ring.pop()
        if f is not None:
            if self.delivered == 0:
                self.first_frame_after_ms = int((time.monotonic() - self.spawned_at) * 1000)
            self.delivered += 1
        return f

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
