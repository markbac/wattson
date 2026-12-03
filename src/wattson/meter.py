"""Settled half-hourly use and cost from Octopus, for electricity and gas.

These are the figures Octopus bills from. They arrive a day or two late, but they know things the live
data can't, such as which half hours a smart charge made cheap and how much of the use was the car.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path

from .octopus import HalfHour, Octopus

log = logging.getLogger(__name__)
FUELS = ("electricity", "gas")
KEEP = timedelta(days=800)
BACKFILL_LIMIT = timedelta(days=400)
CHUNK = timedelta(days=20)
RECHECK = timedelta(days=3)  # settled readings can be corrected for a while


@dataclass(slots=True)
class MeterDay:
    day: date
    rows: list[HalfHour]
    complete: bool

    @property
    def kwh(self) -> float:
        return sum(r.kwh for r in self.rows)

    @property
    def ev_kwh(self) -> float:
        return sum(r.ev_kwh for r in self.rows)

    @property
    def pence(self) -> float | None:
        """Cost of the energy without the standing charge, or None if Octopus gave no costs."""
        return None if any(r.pence is None for r in self.rows) else sum(r.pence for r in self.rows)

    @property
    def standing(self) -> float:
        return sum(r.standing for r in self.rows)


class MeterStore:
    def __init__(self, path: Path, tz: tzinfo):
        self.path = path
        self.tz = tz
        self.rows: dict[str, dict[datetime, HalfHour]] = {f: {} for f in FUELS}
        self.backfilled: dict[str, bool] = dict.fromkeys(FUELS, False)
        self._days: dict[str, list[MeterDay]] = {}
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            for f in FUELS:
                part = raw.get(f) or {}
                self.backfilled[f] = bool(part.get("backfilled"))
                for ts, *rest in part.get("rows") or []:
                    t = datetime.fromtimestamp(ts, UTC)
                    self.rows[f][t] = HalfHour(t, *rest)

    def update(self, octo: Octopus, now: datetime) -> None:
        """Fetch what is new, and one more step of the past until there is none left."""
        changed = False
        for fuel in FUELS:
            have = self.rows[fuel]
            start = (max(have) - RECHECK) if have else now - CHUNK
            changed |= self._merge(fuel, octo.half_hours(fuel, start, now))
            if have and not self.backfilled[fuel]:
                first = min(have)
                older = octo.half_hours(fuel, first - CHUNK, first)
                changed |= self._merge(fuel, older)
                # Nothing older came back, or that is far enough.
                self.backfilled[fuel] = min(have) == first or min(have) < now - BACKFILL_LIMIT
                changed |= self.backfilled[fuel]
        if changed:
            self._days.clear()
            self._save(now)

    @property
    def filling(self) -> bool:
        return any(self.rows[f] and not self.backfilled[f] for f in FUELS)

    def _merge(self, fuel: str, new: list[HalfHour]) -> bool:
        have = self.rows[fuel]
        changed = False
        for r in new:
            if have.get(r.at) != r:
                have[r.at] = r
                changed = True
        return changed

    def _save(self, now: datetime) -> None:
        out = {}
        for f in FUELS:
            self.rows[f] = {t: r for t, r in sorted(self.rows[f].items()) if t > now - KEEP}
            out[f] = {
                "backfilled": self.backfilled[f],
                "rows": [
                    [int(t.timestamp()), r.kwh, r.pence, r.standing, r.ev_kwh, r.ev_pence]
                    for t, r in self.rows[f].items()
                ],
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    def days(self, fuel: str) -> list[MeterDay]:
        """Every local day with readings, oldest first."""
        if fuel not in self._days:
            by_day: dict[date, list[HalfHour]] = defaultdict(list)
            for t, r in sorted(self.rows[fuel].items()):
                by_day[t.astimezone(self.tz).date()].append(r)
            self._days[fuel] = [MeterDay(d, rows, len(rows) >= self._expected(d)) for d, rows in by_day.items()]
        return self._days[fuel]

    def complete_days(self, fuel: str) -> list[MeterDay]:
        return [d for d in self.days(fuel) if d.complete]

    def _expected(self, d: date) -> int:
        """Half hours in local day ``d``: 48, or 46 or 50 when the clocks change."""
        a = datetime.combine(d, time(), self.tz).astimezone(UTC)
        b = datetime.combine(d + timedelta(days=1), time(), self.tz).astimezone(UTC)
        return int((b - a) / timedelta(minutes=30))

    def billed_rates(self, since: datetime) -> dict[datetime, float]:
        """Pence per kWh Octopus charged in each half hour since ``since``."""
        return {
            t: r.pence / r.kwh
            for t, r in self.rows["electricity"].items()
            if t >= since and r.pence is not None and r.kwh > 0.01
        }
