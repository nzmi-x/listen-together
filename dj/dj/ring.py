"""Small thread-safe frame ring buffer between the ffmpeg reader thread and the voice thread."""
from __future__ import annotations

import threading
from collections import deque


class RingBuffer:
    def __init__(self, capacity_frames: int = 50):  # 50 x 20 ms = 1 s
        self.capacity = capacity_frames
        self._q: deque[bytes] = deque()
        self._lock = threading.Lock()

    def push(self, frame: bytes) -> bool:
        """False when full (the producer waits: ffmpeg is already real-time paced)."""
        with self._lock:
            if len(self._q) >= self.capacity:
                return False
            self._q.append(frame)
            return True

    def pop(self) -> bytes | None:
        with self._lock:
            return self._q.popleft() if self._q else None

    def __len__(self) -> int:
        with self._lock:
            return len(self._q)

    def clear(self) -> None:
        with self._lock:
            self._q.clear()
