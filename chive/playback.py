"""Where you stopped in each Library file: `<state dir>/playback.json`."""

from __future__ import annotations

import math
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .util import atomic_write_json, load_json_safely

_START = 15.0        # stopped this soon: as good as not begun
_LIMIT = 20_000


class Playback:
    """rel path → {"at": seconds, "played": bool, "when": epoch}. Thread-safe."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        data, self.warning = load_json_safely(path)
        raw = data.get("files")
        self._files: dict[str, dict[str, Any]] = {
            rel: e for rel, e in (raw.items() if isinstance(raw, dict) else ())
            if isinstance(e, dict) and all(isinstance(e.get(k), (int, float)) for k in ("at", "when"))}

    def note(self, rel: str, at: float, duration: float | None = None) -> dict[str, Any]:
        """Remember being `at` seconds into a file. Near its end it counts as
        played, and starts from the beginning next time."""
        at = float(at)
        length = float(duration or 0)
        if not (math.isfinite(at) and math.isfinite(length)) or at < 0:
            raise ValueError("position must be a number of seconds")
        played = length > 0 and length - at <= min(30.0, length * 0.05)
        with self._lock:
            before = self._files.pop(rel, {})
            if played or at >= _START or before.get("played"):
                self._files[rel] = {"at": 0.0 if played or at < _START else round(at, 1),
                                    "played": played or bool(before.get("played")), "when": time.time()}
            for old in list(self._files)[: max(0, len(self._files) - _LIMIT)]:
                del self._files[old]
            self._save()
        return self.of(rel)

    def of(self, rel: str) -> dict[str, Any]:
        """{"position", "played", "played_at"} for the Library's listing."""
        with self._lock:
            e = self._files.get(rel) or {}
        return {"position": e.get("at", 0), "played": bool(e.get("played")), "played_at": e.get("when")}

    def forget(self, rel: str) -> None:
        with self._lock:
            if self._files.pop(rel, None) is not None:
                self._save()

    def _save(self) -> None:
        try:
            atomic_write_json(self.path, {"version": 1, "files": self._files})
        except OSError as exc:
            print(f"[chive] could not save {self.path.name}: {exc}", file=sys.stderr)
