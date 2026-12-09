"""Persistent index of what each track key is: key -> {title, artist, album, durationMs, isrc, provider}.

The origin sees a key like "qobuz:8767428" long after the /search that listed it. Without metadata, a track its
own provider refuses cannot be found on another provider, so every search row and ingest is recorded here.
Writes are atomic (tmp file + os.replace) and skipped when nothing changed. Oldest entries go past MAX_ENTRIES.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

from .resolver import Track

MAX_ENTRIES = 50_000


def default_path(library_path: Path | None = None) -> Path:
    if env := os.environ.get("LISTEN_TRACKS"):
        return Path(env)
    if library_path is not None:
        return Path(library_path).with_name("tracks.json")
    return Path.home() / ".cache" / "listen-together" / "tracks.json"


class TrackIndex:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self._rows = {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self._rows, separators=(",", ":"), sort_keys=True))
            os.replace(tmp, self.path)
        except OSError:  # an unwritable index must never fail a request; metadata stays in memory
            pass

    def put(self, *tracks: Track) -> None:
        with self._lock:
            changed = False
            for t in tracks:
                if not t.title and not t.artist:
                    continue  # nothing worth remembering
                row = {"title": t.title, "artist": t.artist, "album": t.album, "durationMs": t.duration_ms,
                       "isrc": t.isrc, "provider": t.provider}
                if self._rows.get(t.key) != row:
                    self._rows.pop(t.key, None)
                    self._rows[t.key] = row
                    changed = True
            while len(self._rows) > MAX_ENTRIES:
                self._rows.pop(next(iter(self._rows)))
                changed = True
            if changed:
                self._save()

    def get(self, key: str) -> Track | None:
        with self._lock:
            r = self._rows.get(key)
        if not r:
            return None
        prov, _, tid = key.partition(":")
        try:
            return Track(key=key, provider=r.get("provider") or prov, id=tid, title=str(r["title"]),
                         artist=str(r["artist"]), album=str(r.get("album") or ""),
                         duration_ms=int(r["durationMs"]) if r.get("durationMs") else None, isrc=r.get("isrc") or None)
        except (KeyError, TypeError, ValueError):
            return None

    def owners(self, bare: str) -> list[str]:
        """Keys of the form "<provider>:<bare>" in the index."""
        with self._lock:
            return sorted(k for k in self._rows if k.partition(":")[2] == bare)

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)


class MatchCache:
    """query hash -> match result, so /match for the same song is free. Persisted like TrackIndex."""

    MAX = 20_000

    def __init__(self, path: Path | None = None, persist: bool = True):
        self.persist = persist and path is not None
        self.path = Path(path) if path else Path("matches.json")
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        if not self.persist:
            return
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self._rows = {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    @staticmethod
    def hash(title: str, artist: str, duration_ms: int | None, isrc: str | None) -> str:
        norm = [" ".join((title or "").casefold().split()), " ".join((artist or "").casefold().split()),
                int(duration_ms or 0), (isrc or "").upper()]
        return hashlib.sha256(json.dumps(norm).encode()).hexdigest()[:32]

    def get(self, h: str) -> dict | None:
        with self._lock:
            return self._rows.get(h)

    def put(self, h: str, row: dict) -> None:
        with self._lock:
            self._rows.pop(h, None)
            self._rows[h] = row
            while len(self._rows) > self.MAX:
                self._rows.pop(next(iter(self._rows)))
            if not self.persist:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps(self._rows, separators=(",", ":"), sort_keys=True))
                os.replace(tmp, self.path)
            except OSError:
                pass
