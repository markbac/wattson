"""Daily running totals per category, persisted so restarts don't lose the day."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path

from .ambient import Ambient
from .models import Allocation, Event
from .tariff import Rates, half_hour

INTERVAL = timedelta(seconds=10)
MAX_GAP = timedelta(minutes=1)  # longer gaps are missing data, not a few skipped readings
HISTORY_DAYS = 800
EVENTS = 300  # kept for a day; the largest 50 once it is archived


@dataclass
class Day:
    day: str
    kwh: dict[str, float] = field(default_factory=dict)
    pence: dict[str, float] = field(default_factory=dict)
    ev_peak_kwh: float = 0.0
    kettle_starts: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    samples: int = 0
    hourly_kwh: list[float] = field(default_factory=lambda: [0.0] * 24)  # by local hour
    temp_sum: float = 0.0
    temp_n: int = 0  # samples with a temperature
    temp_min: float | None = None
    temp_max: float | None = None
    deficit_sum: float = 0.0  # degrees below the heating base, summed over samples with a temperature
    dark_hours: float = 0.0
    dark_kwh: float = 0.0
    sunrise: str | None = None
    sunset: str | None = None
    daylight_hours: float | None = None
    switches: dict[str, dict] = field(default_factory=dict)  # entity -> on_minutes, kwh, starts
    evening_lights_on: str | None = None  # first switch-on after noon
    evening_lights_lux: float | None = None  # outdoor light level at that moment
    peak_kwh: dict[str, float] = field(default_factory=dict)  # per category, at the full rate
    # Half hour -> its price and kWh per category, so costs can follow when the price becomes known.
    slots: dict[str, dict] = field(default_factory=dict)

    @property
    def temp_mean(self) -> float | None:
        return self.temp_sum / self.temp_n if self.temp_n else None

    @property
    def degree_days(self) -> float | None:
        """Heating degree days: the average shortfall below the heating base."""
        return self.deficit_sum / self.temp_n if self.temp_n else None


@dataclass
class State:
    last_ts: str | None = None
    last_reading: str | None = None  # the newest from the meter, counted or not
    floor_w: float | None = None
    today: Day | None = None
    yesterday: Day | None = None
    light_steps: list[dict] = field(default_factory=list)  # recent switchings: entities changed, meter step
    plug_steps: list[dict] = field(default_factory=list)  # the same, measured by the plug that feeds them
    smart_slots: list[str] = field(default_factory=list)  # half hours the car charged with Octopus in control
    lights: dict[str, dict] = field(default_factory=dict)  # entity -> name, watts and where those came from


def _entries(events: list[Event]) -> list[dict]:
    """What the day's list shows: the bursts of one cooking session are a single entry."""
    groups: dict[tuple, list[Event]] = {}
    for e in events:
        if e.category is None and e.watts < 900:
            continue
        groups.setdefault(("session", e.session) if e.session else ("event", e.start), []).append(e)
    out = []
    for group in groups.values():
        first, kwh = group[0], sum(e.kwh for e in group)
        on = sum(e.seconds for e in group)
        entry = {
            "start": (first.session or first.start).isoformat(),
            "minutes": round((group[-1].end - (first.session or first.start)).total_seconds() / 60, 1),
            "watts": round(kwh * 3.6e6 / on) if on else round(first.watts),  # while it was on
            "category": first.category or "unidentified",
            "kwh": round(kwh, 3),
        }
        if first.appliance:
            entry["appliance"] = first.appliance
        if len(group) > 1:
            entry["bursts"] = len(group)
        out.append(entry)
    return out


def _hours(previous: datetime | None, at: datetime) -> float:
    """How long the reading at ``at`` stands for. Octopus skips about one in 30; the next one covers the gap."""
    gap = at - previous if previous else INTERVAL
    return (gap if gap <= MAX_GAP else INTERVAL) / timedelta(hours=1)


class Ledger:
    def __init__(self, path: Path, tz: tzinfo):
        self.path = path
        self.history_path = path.with_name("history.json")
        self.tz = tz
        self.state = State()
        self.history: list[dict] = []  # completed days before yesterday, oldest first
        self._history_changed = False
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.state = State(
                last_ts=raw.get("last_ts"),
                last_reading=raw.get("last_reading"),
                floor_w=raw.get("floor_w"),
                today=Day(**raw["today"]) if raw.get("today") else None,
                yesterday=Day(**raw["yesterday"]) if raw.get("yesterday") else None,
                light_steps=raw.get("light_steps") if isinstance(raw.get("light_steps"), list) else [],
                plug_steps=raw.get("plug_steps") if isinstance(raw.get("plug_steps"), list) else [],
                lights=raw.get("lights") or {},
                smart_slots=raw.get("smart_slots") or [],
            )
        if self.history_path.exists():
            self.history = json.loads(self.history_path.read_text(encoding="utf-8"))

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
                consecutive = today.day == (d - timedelta(days=1)).isoformat()
                self._archive(yesterday)
                if not consecutive:
                    self._archive(today)
                self.state.yesterday = today if consecutive else None
            self.state.today = Day(key)
            return self.state.today
        if key == today.day:
            return today
        if yesterday is not None and key == yesterday.day:
            return yesterday
        return None

    def _archive(self, day: Day | None) -> None:
        if day is not None and all(h["day"] != day.day for h in self.history):
            day.slots = {}  # only needed while the price can still change
            largest = sorted(day.events, key=lambda e: e.get("kwh", e["watts"] * e["minutes"] / 60000))[-50:]
            day.events = sorted(largest, key=lambda e: e["start"])
            self.history = (self.history + [asdict(day)])[-HISTORY_DAYS:]
            self._history_changed = True

    def completed_days(self) -> list[Day]:
        """Every finished day on record, oldest first."""
        days = [Day(**h) for h in self.history]
        if self.state.yesterday is not None:
            days.append(self.state.yesterday)
        return days

    def add(
        self,
        allocations: list[Allocation],
        events: list[Event],
        rates: Rates,
        amb: Ambient | None = None,
        relist_from: datetime | None = None,
    ) -> int:
        """Add allocations newer than ``last_ts``. Returns how many samples were added.

        A cooking session grows from poll to poll, so listed events that began at or after ``relist_from`` are
        replaced by what ``events`` says now. ``events`` must then hold everything since that time."""
        last = self.last_ts
        added = 0
        for a in allocations:
            if last and a.at <= last:
                continue
            hours = _hours(last, a.at)
            last = a.at
            self.state.last_ts = a.at.isoformat()
            day = self._day(a.at.astimezone(self.tz).date())
            if day is None:
                continue
            slot = day.slots.setdefault(
                half_hour(a.at).isoformat(), {"p": rates.pence(a.at), "peak": not rates.is_offpeak(a.at), "kwh": {}}
            )
            for cat, w in a.parts.items():
                kwh = w / 1000 * hours
                day.kwh[cat] = day.kwh.get(cat, 0.0) + kwh
                day.pence[cat] = day.pence.get(cat, 0.0) + kwh * slot["p"]
                slot["kwh"][cat] = slot["kwh"].get(cat, 0.0) + kwh
                if slot["peak"]:
                    self._add_peak(day, cat, kwh)
            total_kwh = a.total / 1000 * hours
            day.samples += 1
            day.hourly_kwh[a.at.astimezone(self.tz).hour] += total_kwh
            if amb is not None:
                self._add_ambient(day, a.at, hours, total_kwh, amb)
            added += 1

        for e in events:
            if e.category == "kettle" and (day := self._day(e.start.astimezone(self.tz).date())) is not None:
                key = e.start.isoformat()
                if key not in day.kettle_starts:
                    day.kettle_starts.append(key)
        if relist_from is not None:
            for day in (self.state.yesterday, self.state.today):
                if day is not None:
                    day.events = [x for x in day.events if datetime.fromisoformat(x["start"]) < relist_from]
        for entry in _entries(events):
            start = datetime.fromisoformat(entry["start"])
            if relist_from is not None and start < relist_from:
                continue
            day = self._day(start.astimezone(self.tz).date())
            if day is not None and all(x["start"] != entry["start"] for x in day.events):
                day.events = sorted(day.events + [entry], key=lambda x: x["start"])[-EVENTS:]
        return added

    @staticmethod
    def _add_peak(day: Day, cat: str, kwh: float) -> None:
        day.peak_kwh[cat] = day.peak_kwh.get(cat, 0.0) + kwh
        if cat == "ev":
            day.ev_peak_kwh = max(0.0, day.ev_peak_kwh + kwh)

    def reprice(self, rates: Rates) -> None:
        """Correct today's and yesterday's costs where the price of a half hour has changed since it was counted."""
        for day in (self.state.yesterday, self.state.today):
            for key, slot in day.slots.items() if day else ():
                t = datetime.fromisoformat(key)
                p, peak = rates.pence(t), not rates.is_offpeak(t)
                for cat, kwh in slot["kwh"].items():
                    day.pence[cat] += kwh * (p - slot["p"])
                    if peak != slot["peak"]:
                        self._add_peak(day, cat, kwh if peak else -kwh)
                slot["p"], slot["peak"] = p, peak

    def _add_ambient(self, day: Day, t: datetime, hours: float, kwh: float, amb: Ambient) -> None:
        temp = amb.temp(t)
        if temp is not None:
            day.temp_sum += temp
            day.temp_n += 1
            day.temp_min = temp if day.temp_min is None else min(day.temp_min, temp)
            day.temp_max = temp if day.temp_max is None else max(day.temp_max, temp)
            day.deficit_sum += max(0.0, amb.heating_base_c - temp)
        if amb.dark(t):
            day.dark_hours += hours
            day.dark_kwh += kwh
        if day.daylight_hours is None and (times := amb.sun_times(date.fromisoformat(day.day))):
            rise, set_, hours = times
            day.sunrise = rise.isoformat() if rise else None
            day.sunset = set_.isoformat() if set_ else None
            day.daylight_hours = round(hours, 2)

    def add_switches(
        self,
        on: dict[str, list[tuple[datetime, datetime]]],
        watts: dict[str, float],
        category: dict[str, str],
        since: datetime | None,
        until: datetime,
        amb: Ambient | None = None,
    ) -> None:
        """Count on-time, energy and switch-ons for the part of each on-period in (since, until]."""
        for eid, spans in on.items():
            w = watts.get(eid) or 0.0
            for a, b in spans:
                if a > until or (since is not None and b <= since):
                    continue
                if (since is None or a > since) and a <= until:
                    self._switched_on(eid, a, category.get(eid) == "lighting", amb)
                a, b = max(a, since) if since else a, min(b, until)
                while a < b:
                    local = a.astimezone(self.tz)
                    midnight = datetime.combine(local.date() + timedelta(days=1), time(), self.tz)
                    seg_end = min(b, midnight)
                    day = self._day(local.date())
                    if day is not None:
                        st = day.switches.setdefault(eid, {"on_minutes": 0.0, "kwh": 0.0, "starts": 0})
                        secs = (seg_end - a).total_seconds()
                        st["on_minutes"] = round(st["on_minutes"] + secs / 60, 2)
                        st["kwh"] = round(st["kwh"] + w * secs / 3.6e6, 4)
                    a = seg_end

    def _switched_on(self, eid: str, t: datetime, is_light: bool, amb: Ambient | None) -> None:
        local = t.astimezone(self.tz)
        day = self._day(local.date())
        if day is None:
            return
        day.switches.setdefault(eid, {"on_minutes": 0.0, "kwh": 0.0, "starts": 0})["starts"] += 1
        if (
            is_light
            and local.hour >= 12
            and (day.evening_lights_on is None or t < datetime.fromisoformat(day.evening_lights_on))
        ):
            day.evening_lights_on = t.isoformat()
            day.evening_lights_lux = amb.lux(t) if amb else None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.state), indent=1), encoding="utf-8")
        tmp.replace(self.path)
        if self._history_changed:
            self.save_history()

    def save_history(self) -> None:
        tmp = self.history_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.history), encoding="utf-8")
        tmp.replace(self.history_path)
        self._history_changed = False
