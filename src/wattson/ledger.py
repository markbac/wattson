"""Daily running totals per category, persisted so restarts don't lose the day."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path

from .models import Allocation, Event
from .tariff import Rates

SAMPLE_HOURS = 10 / 3600


@dataclass
class Day:
    day: str
    kwh: dict[str, float] = field(default_factory=dict)
    pence: dict[str, float] = field(default_factory=dict)
    ev_peak_kwh: float = 0.0
    kettle_starts: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)


@dataclass
class State:
    last_ts: str | None = None
    floor_w: float | None = None
    today: Day | None = None
    yesterday: Day | None = None


class Ledger:
    def __init__(self, path: Path, tz: tzinfo):
        self.path = path
        self.tz = tz
        self.state = State()
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.state = State(
                last_ts=raw.get("last_ts"),
                floor_w=raw.get("floor_w"),
                today=Day(**raw["today"]) if raw.get("today") else None,
                yesterday=Day(**raw["yesterday"]) if raw.get("yesterday") else None,
            )

    @property
    def last_ts(self) -> datetime | None:
        return datetime.fromisoformat(self.state.last_ts) if self.state.last_ts else None

    def _day(self, d: date) -> Day | None:
        """The Day record for ``d``. Moves forward at midnight; never goes back.
        Returns None for dates older than yesterday."""
        key = d.isoformat()
        today, yesterday = self.state.today, self.state.yesterday
        if today is None or key > today.day:
            if today is not None:
                self.state.yesterday = today if today.day == (d - timedelta(days=1)).isoformat() else None
            self.state.today = Day(key)
            return self.state.today
        if key == today.day:
            return today
        if yesterday is not None and key == yesterday.day:
            return yesterday
        return None

    def add(self, allocations: list[Allocation], events: list[Event], rates: Rates) -> int:
        """Add allocations newer than ``last_ts``. Returns how many samples were added."""
        last = self.last_ts
        added = 0
        for a in allocations:
            if last and a.at <= last:
                continue
            self.state.last_ts = a.at.isoformat()
            day = self._day(a.at.astimezone(self.tz).date())
            if day is None:
                continue
            p = rates.pence(a.at)
            for cat, w in a.parts.items():
                kwh = w / 1000 * SAMPLE_HOURS
                day.kwh[cat] = day.kwh.get(cat, 0.0) + kwh
                day.pence[cat] = day.pence.get(cat, 0.0) + kwh * p
                if cat == "ev" and not rates.is_offpeak(a.at):
                    day.ev_peak_kwh += kwh
            added += 1

        for e in events:
            if e.category is None and e.watts < 900:
                continue
            day = self._day(e.start.astimezone(self.tz).date())
            if day is None:
                continue
            key = e.start.isoformat()
            if e.category == "kettle" and key not in day.kettle_starts:
                day.kettle_starts.append(key)
            if all(x["start"] != key for x in day.events):
                day.events.append(
                    {
                        "start": key,
                        "minutes": round(e.seconds / 60, 1),
                        "watts": round(e.watts),
                        "category": e.category or "unidentified",
                    }
                )
                day.events = day.events[-50:]
        return added

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.state), indent=1), encoding="utf-8")
        tmp.replace(self.path)
