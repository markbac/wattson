"""Each day's power in five-minute steps, by category, for the dashboard's day view. One small file per day."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, tzinfo
from pathlib import Path

from .ledger import Day
from .models import Allocation
from .tariff import Rates, half_hour

STEP_MIN = 5
BINS = 24 * 60 // STEP_MIN
KEEP_DAYS = 800
NAME = re.compile(r"\d{4}-\d{2}-\d{2}")


class Timeline:
    def __init__(self, folder: Path, tz: tzinfo):
        self.folder = folder
        self.tz = tz
        self._open: dict[str, dict] = {}  # days still being added to

    def _load(self, day: str) -> dict:
        if day not in self._open:
            path = self.folder / f"{day}.json"
            if path.exists():
                self._open[day] = json.loads(path.read_text(encoding="utf-8"))
            else:
                self._open[day] = {"day": day, "n": [0] * BINS, "w": {}, "price": [None] * 48, "events": []}
        return self._open[day]

    def add(self, allocations: list[Allocation], rates: Rates, days: list[Day | None]) -> None:
        """Add new readings, and refresh the events and prices of the days given."""
        touched = {d.day for d in days if d is not None}
        for a in allocations:
            local = a.at.astimezone(self.tz)
            key = local.date().isoformat()
            rec = self._load(key)
            touched.add(key)
            i = (local.hour * 60 + local.minute) // STEP_MIN
            n = rec["n"][i]
            rec["n"][i] = n + 1
            for cat in set(a.parts) | set(rec["w"]):
                series = rec["w"].setdefault(cat, [0.0] * BINS)
                series[i] = round((series[i] * n + a.parts.get(cat, 0.0)) / (n + 1), 1)
            rec["price"][local.hour * 2 + local.minute // 30] = round(rates.pence(half_hour(a.at)), 2)
        for d in days:
            if d is None:
                continue
            rec = self._load(d.day)
            rec["events"] = d.events
            for slot, s in d.slots.items():
                t = datetime.fromisoformat(slot).astimezone(self.tz)
                rec["price"][t.hour * 2 + t.minute // 30] = round(s["p"], 2)
        for key in touched:
            self._save(key)
        for key in sorted(self._open)[:-2]:  # only today and yesterday still change
            del self._open[key]

    def _save(self, key: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.folder / f"{key}.tmp"
        tmp.write_text(json.dumps(self._open[key], separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.folder / f"{key}.json")

    def prune(self) -> None:
        for d in self.days()[:-KEEP_DAYS]:
            (self.folder / f"{d}.json").unlink(missing_ok=True)

    def days(self) -> list[str]:
        if not self.folder.exists():
            return []
        return sorted(p.stem for p in self.folder.glob("*.json") if NAME.fullmatch(p.stem))

    def read(self, day: str) -> bytes | None:
        """The file for ``day``. Safe to call from another thread: files are replaced whole."""
        try:
            name = date.fromisoformat(day).isoformat()  # never a path
            return (self.folder / f"{name}.json").read_bytes()
        except (ValueError, OSError):
            return None
