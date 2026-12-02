"""Tiny JSON state file: what has been posted / is awaiting approval / is half-published.

This is what makes re-runs safe: the scheduler can fire twice, or a run can die mid-way, and the
account still gets exactly one post per day.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.path = self.dir / "state.json"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"posted": {}, "pending": {}, "inflight": {}, "rejected": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for key in ("posted", "pending", "inflight", "rejected"):
            data.setdefault(key, {})
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written state file

    # posted ----------------------------------------------------------------
    def is_posted(self, day: str) -> bool:
        return day in self._load()["posted"]

    def mark_posted(self, day: str, media_id: str | None, permalink: str | None, creation_id: str) -> None:
        data = self._load()
        data["posted"][day] = {"media_id": media_id, "permalink": permalink, "creation_id": creation_id, "at": _now()}
        data["inflight"].pop(day, None)
        data["pending"].pop(day, None)
        self._save(data)

    # inflight (container built, publish not confirmed) ------------------------
    def get_inflight(self, day: str) -> str | None:
        return self._load()["inflight"].get(day)

    def set_inflight(self, day: str, creation_id: str) -> None:
        data = self._load()
        data["inflight"][day] = creation_id
        self._save(data)

    def clear_inflight(self, day: str) -> None:
        data = self._load()
        data["inflight"].pop(day, None)
        self._save(data)

    # approval queue --------------------------------------------------------
    def set_pending(self, day: str, out_dir: Path) -> None:
        data = self._load()
        data["pending"][day] = {"dir": str(out_dir), "created": _now()}
        self._save(data)

    def get_pending(self, day: str) -> dict[str, Any] | None:
        return self._load()["pending"].get(day)

    def mark_rejected(self, day: str) -> None:
        data = self._load()
        data["pending"].pop(day, None)
        data["rejected"][day] = _now()
        self._save(data)
