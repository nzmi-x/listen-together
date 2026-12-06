"""JSON-backed library index: track key -> where its best copy lives.

entry = {digest, quality:{bitDepth,sampleRate}|None, source, at, lossy, meta:{...}}
`quality` is None for lossy copies (true rate/depth unknown). `meta` keeps what is
needed to re-resolve the track later (isrc, title, artist, album, durationMs).
Writes are atomic (tmp file + os.replace) and guarded by a thread lock.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path


def default_path() -> Path:
    if env := os.environ.get("LISTEN_LIBRARY"):
        return Path(env)
    return Path.home() / ".cache" / "listen-together" / "library.json"


class Library:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self._entries = data
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self._entries, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def get(self, key: str) -> dict | None:
        with self._lock:
            e = self._entries.get(key)
            return copy.deepcopy(e) if e else None

    def put(self, key: str, entry: dict) -> None:
        with self._lock:
            self._entries[key] = entry
            self._save()

    def remove(self, key: str) -> None:
        with self._lock:
            if self._entries.pop(key, None) is not None:
                self._save()

    def all(self) -> dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._entries)

    def digests(self) -> set[str]:
        with self._lock:
            return {e["digest"] for e in self._entries.values()}
