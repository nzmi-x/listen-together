"""Thread-safe JSON file store with atomic, owner-only writes."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


def default_path() -> Path:
    return Path(os.environ.get("LISTEN_USERS") or "./users.json")


class JsonStore:
    """One document: {"users": {...}, "edges": {...}, "invites": {...}, "policies": {...}}. Mutate under `with store.lock:`
    then call `save()`. Writes go to a tmp file (mode 0600) and are os.replace()d into place."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else default_path()
        self.lock = threading.RLock()
        self.data: dict = {"users": {}, "edges": {}, "invites": {}, "policies": {}, "rooms": {}}
        try:
            loaded = json.loads(self.path.read_text())
            if isinstance(loaded, dict):
                for k in self.data:
                    if isinstance(loaded.get(k), dict):
                        self.data[k] = loaded[k]
        except (OSError, ValueError):
            pass  # missing or corrupt file: start empty

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(self.data, fh, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
