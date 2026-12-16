"""Single runs of an appliance that tells Home Assistant when it is running, such as a smart washing machine."""

from __future__ import annotations

import bisect
import json
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from statistics import mean, median

from .config import Appliance
from .tariff import Rates
from .timeline import BINS, STEP_MIN, Timeline

RUNNING = {"run", "running", "on", "wash", "washing", "drying", "active"}
SHORTEST = timedelta(minutes=10)
LATE = timedelta(minutes=45)  # energy and water can be reported this long after the end
LOOK_BACK = timedelta(days=9)  # Home Assistant keeps about ten days of detail
History = dict[str, list[tuple[datetime, str]]]


def runs(states: list[tuple[datetime, str]]) -> list[tuple[datetime, datetime]]:
    """Finished runs. Dropping offline part-way through doesn't end one."""
    out, since = [], None
    for t, state in states:
        if state in ("unavailable", "unknown"):
            continue
        if state.lower() in RUNNING:
            since = since or t
        elif since is not None:
            if t - since >= SHORTEST:
                out.append((since, t))
            since = None
    return out


def starts(states: list[tuple[datetime, str]]) -> list[datetime]:
    """When each run began, finished or not."""
    out, running = [], False
    for t, state in states:
        if state in ("unavailable", "unknown"):
            continue
        now = state.lower() in RUNNING
        if now and not running:
            out.append(t)
        running = now
    return out


def _counter(history: list[tuple[datetime, str]]) -> list[tuple[datetime, float]]:
    out = []
    for t, v in history:
        try:
            out.append((t, float(v)))
        except ValueError:
            continue
    return out


def _rise(points: list[tuple[datetime, float]], start: datetime, end: datetime) -> float | None:
    """How much a counter went up between two times. None if it wasn't reporting or was reset."""
    times = [t for t, _ in points]
    i, j = bisect.bisect_right(times, start) - 1, bisect.bisect_right(times, end) - 1
    if i < 0 or points[j][1] < points[i][1]:
        return None
    return round(points[j][1] - points[i][1], 2)


def meter_extra(timeline: Timeline | None, start: datetime, end: datetime, tz: tzinfo) -> float | None:
    """The most the run can have used: what the house took above its level just before and after.
    Other things coming on at the same time are in there too. The car and kettle are left out."""
    if timeline is None:
        return None
    a, b = start.astimezone(tz), end.astimezone(tz)
    raw = timeline.read(a.date().isoformat())
    if raw is None or a.date() != b.date():
        return None
    rec = json.loads(raw)
    i, j = (x.hour * 60 // STEP_MIN + x.minute // STEP_MIN for x in (a, b))
    level = [
        sum(v[k] for c, v in rec["w"].items() if c not in ("ev", "kettle")) if rec["n"][k] else None
        for k in range(BINS)
    ]
    during = level[i : j + 1]
    around = [w for w in level[max(0, i - 4) : i] + level[j + 1 : j + 5] if w is not None]
    if None in during or len(around) < 4:
        return None
    return round(max(0.0, sum(w - median(around) for w in during) * STEP_MIN / 60 / 1000), 2)


class ApplianceLog:
    """Every run seen, kept for good: Home Assistant forgets the detail after about ten days."""

    def __init__(self, path: Path):
        self.path = path
        self.runs: dict[str, dict[str, dict]] = {}
        if path.exists():
            self.runs = json.loads(path.read_text(encoding="utf-8"))

    def update(self, name: str, a: Appliance, history: History, rates: Rates, timeline: Timeline | None) -> None:
        found = runs(history.get(a.state, []))
        energy = _counter(history.get(a.energy, []))
        water = _counter(history.get(a.water, [])) if a.water else []
        log = self.runs.setdefault(name, {})
        for k, (start, end) in enumerate(found):
            until = min(end + LATE, found[k + 1][0]) if k + 1 < len(found) else end + LATE
            kwh = _rise(energy, start, until)
            litres = _rise(water, start, until) if water else None
            if litres is not None and litres < 2 and (kwh or 0) < 0.1:
                continue  # a spin or a cancelled start, not a wash
            price = mean(
                rates.pence(start + i * timedelta(minutes=5)) for i in range(int((end - start).seconds / 300) + 1)
            )
            key = start.astimezone(UTC).isoformat(timespec="seconds")
            old = log.get(key, {})
            extra = meter_extra(timeline, start, end, rates.tz)
            log[key] = {
                "end": end.astimezone(UTC).isoformat(timespec="seconds"),
                "kwh": kwh if kwh is not None else old.get("kwh"),
                "litres": litres if litres is not None else old.get("litres"),
                "pence": round(price, 2),
                "meter_kwh": extra if extra is not None else old.get("meter_kwh"),
            }
        self.runs[name] = dict(sorted(log.items()))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.runs, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def monthly(changes: dict[datetime, float], water: dict[datetime, float], tz: tzinfo) -> list[dict]:
    """Energy and water the appliance reported in each month. Resets and impossible jumps are left out."""
    out: dict[str, dict] = {}
    for key, series, most in (("kwh", changes, 15.0), ("litres", water, 400.0)):
        for t, v in series.items():
            if 0 < v < most:
                m = out.setdefault(t.astimezone(tz).strftime("%Y-%m"), {"kwh": 0.0, "litres": 0.0})
                m[key] += v
    return [{"m": m, "kwh": round(x["kwh"], 1), "litres": round(x["litres"])} for m, x in sorted(out.items())]


def summary(log: dict[str, dict], now: datetime) -> dict | None:
    """The last run, and the last 30 days."""
    if not log:
        return None
    month = [r for t, r in log.items() if datetime.fromisoformat(t) > now - timedelta(days=30)]
    start, last = list(log.items())[-1]
    kwh = [r["kwh"] for r in month if r["kwh"] is not None]
    litres = [r["litres"] for r in month if r["litres"] is not None]
    cost = [r["kwh"] * r["pence"] / 100 for r in month if r["kwh"] is not None]
    return {
        "started": start,
        "ended": last["end"],
        "kwh": last["kwh"],
        "litres": last["litres"],
        "cost_gbp": None if last["kwh"] is None else round(last["kwh"] * last["pence"] / 100, 2),
        "most_by_meter_kwh": last["meter_kwh"],
        "runs_30d": len(month),
        "kwh_30d": round(sum(kwh), 1),
        "litres_30d": round(sum(litres)),
        "cost_30d_gbp": round(sum(cost), 2),
    }
