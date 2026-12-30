"""Persistent sync state: which Strava activities were handled, and the cursor."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ATTEMPTS = 3
FINAL = {"uploaded", "duplicate", "skipped"}


class State:
    def __init__(self, path: Path):
        self.path = path
        data: dict[str, Any] = {}
        if path.is_file():
            data = json.loads(path.read_text())
        self.cursor: int = int(data.get("cursor", 0))  # epoch of newest handled start
        self.activities: dict[str, dict[str, Any]] = data.get("activities", {})

    def is_done(self, strava_id: int) -> bool:
        entry = self.activities.get(str(strava_id))
        if not entry:
            return False
        return entry["status"] in FINAL or entry.get("attempts", 0) >= MAX_ATTEMPTS

    def record(self, strava_id: int, status: str, start_epoch: int, **extra: Any) -> None:
        prev = self.activities.get(str(strava_id), {})
        entry = {
            "status": status,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "attempts": prev.get("attempts", 0) + (1 if status == "error" else 0),
            **{k: v for k, v in extra.items() if v is not None},
        }
        self.activities[str(strava_id)] = entry
        if status in FINAL:
            self.cursor = max(self.cursor, start_epoch)
        self.save()

    def forget(self, strava_id: int) -> None:
        self.activities.pop(str(strava_id), None)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(
            {"cursor": self.cursor, "activities": self.activities}, indent=2, sort_keys=True
        ))
        tmp.replace(self.path)
