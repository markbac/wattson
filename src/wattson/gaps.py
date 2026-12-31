"""Fill days the live readings missed, from Octopus's settled half hours.

A half hour gives one total, too coarse to recognise a kettle or an oven in. What measures itself (the car, plugs, a
UPS) is taken out of it, then loads on a timer if there is room for them, and the rest is called NOT_SPLIT.

Nothing here is stored. It is worked out afresh from the settled readings and the live record, so readings that turn
up later simply take over, and no energy is counted twice.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime

from .config import KnownLoad, ScheduledLoad, watts_each
from .ledger import Day
from .meter import MeterDay
from .octopus import HalfHour
from .tariff import Rates
from .timeline import STEP_MIN, Timeline

NOT_SPLIT = "not_broken_down"
FULL_DAY = 0.9 * 8640  # readings that make a day count as recorded, as elsewhere on the dashboard
STEPS = 30 // STEP_MIN  # in a half hour
ENOUGH = STEPS - 1  # steps that make a half hour count as recorded
Means = dict[str, dict[datetime, float]]


def fill(
    elec: list[MeterDay],
    recorded: list[Day],
    timeline: Timeline | None,
    loads: Sequence[KnownLoad],
    scheduled: Sequence[ScheduledLoad],
    means: Means,
    rates: Rates,
) -> dict[str, dict]:
    """Every settled day since the record began that wasn't recorded in full, by date."""
    days = timeline.days() if timeline is not None else []
    if not days:
        return {}
    whole = {d.day for d in recorded if d.samples >= FULL_DAY}
    out = {}
    for d in elec:
        key = d.day.isoformat()
        if key >= days[0] and key not in whole:
            raw = timeline.read(key)
            out[key] = _day(d, json.loads(raw) if raw else None, loads, scheduled, means, rates)
    return out


def _day(d: MeterDay, rec: dict | None, loads, scheduled, means: Means, rates: Rates) -> dict:
    """``slots`` holds only what was filled in, by half hour of the clock. ``kwh`` and ``gbp`` are the whole day,
    recorded part included, and ``whole`` lists the categories known all through it."""
    kwh, gbp = defaultdict(float), defaultdict(float)
    slots: dict[int, list[dict[str, float]]] = defaultdict(list)
    hours: dict[int, list[tuple[dict, float]]] = defaultdict(list)
    known, unknown = {NOT_SPLIT, "ev"}, set()
    known |= {k.category for k in loads}
    # Octopus works out the car's share after the rest. Until it has, the charger's own sensor says what it took.
    billed_car = d.pence is not None and d.ev_kwh > 0
    for r in d.rows:
        local = r.at.astimezone(rates.tz)
        i = local.hour * 2 + local.minute // 30
        live, missing = _recorded(rec, i)
        if missing:
            total = sum(live.values())
            if total > r.kwh:  # the settled figure is the one to believe
                live = {c: k * r.kwh / total for c, k in live.items()}
            extra, absent = _split(r, live, i, missing, loads, scheduled, means, billed_car)
            unknown |= absent
            slots[i].append(extra)
        else:
            extra = {}
        parts = {c: live.get(c, 0.0) + extra.get(c, 0.0) for c in {*live, *extra}}
        price = r.pence / r.kwh if r.pence is not None and r.kwh > 0.01 else rates.pence(r.at)
        for c, k in parts.items():
            kwh[c] += k
            gbp[c] += k * price / 100
        hours[local.hour].append((parts, price))
    return {
        "kwh": {c: round(v, 3) for c, v in kwh.items()},
        "gbp": {c: round(v, 3) for c, v in gbp.items()},
        "whole": sorted((known - unknown) & set(kwh)),
        # The hour repeated in October has two half hours to a place, shown as their average.
        "slots": {i: _average([(x, 0.0) for x in xs])[0] for i, xs in slots.items()},
        "hours": {h: _average(xs, 2) for h, xs in hours.items()},
    }


def _average(rows: list[tuple[dict, float]], times: int = 1) -> tuple[dict, dict]:
    """The average half hour of ``rows``, ``times`` over: its kWh and its pounds."""
    kwh, gbp = defaultdict(float), defaultdict(float)
    for parts, price in rows:
        for c, k in parts.items():
            kwh[c] += k * times / len(rows)
            gbp[c] += k * price / 100 * times / len(rows)
    return {c: round(v, 4) for c, v in kwh.items()}, {c: round(v, 4) for c, v in gbp.items()}


def _recorded(rec: dict | None, i: int) -> tuple[dict[str, float], list[int]]:
    """kWh per category recorded live in half hour ``i``, and the steps of it with no readings."""
    steps = range(i * STEPS, (i + 1) * STEPS)
    have = [s for s in steps if rec is not None and rec["n"][s]]
    if not have:
        return {}, list(steps)
    done = len(have) >= ENOUGH
    # A lone missing step is taken to be like the others. Otherwise each step stands only for itself.
    each = (STEPS / len(have) if done else 1) * STEP_MIN / 60 / 1000
    live = {c: sum(w[s] for s in have) * each for c, w in rec["w"].items()}
    return live, [] if done else [s for s in steps if s not in have]


def _split(
    r: HalfHour, live: dict[str, float], i: int, missing: list[int], loads, scheduled, means: Means, billed_car: bool
) -> tuple[dict[str, float], set[str]]:
    """Share out what the live readings missed of one half hour. Also returns the categories with a load that
    nothing is known about in that hour."""
    left = max(0.0, r.kwh - sum(live.values()))
    share = len(missing) / STEPS
    out: dict[str, float] = {}
    absent: set[str] = set()

    def take(category: str, kwh: float) -> None:
        nonlocal left
        kwh = min(max(0.0, kwh), left)
        if kwh > 0:
            out[category] = out.get(category, 0.0) + kwh
            left -= kwh

    if billed_car:
        take("ev", r.ev_kwh - live.get("ev", 0.0))
    for k in loads:
        if billed_car and k.category == "ev":
            continue
        scale = watts_each(k.unit, k.full_w)
        mean = means.get(k.entity_id, {}).get(r.at.replace(minute=0))
        watts = k.offline_w if mean is None or scale is None else mean * scale
        if watts is None:
            absent.add(k.category)
            continue
        take(k.category, watts / 1000 / 2 * share)
    for load in scheduled:
        on = sum(1 for s in missing if _runs(load, s * STEP_MIN))
        want = load.watts / 1000 * on * STEP_MIN / 60
        if on and want <= left:  # with less than that used, it can't have been running
            take(load.category, want)
    if left > 0:
        out[NOT_SPLIT] = left
    return out, absent


def _runs(load: ScheduledLoad, minute: int) -> bool:
    """Whether the timer has ``load`` on at ``minute`` of the day."""
    for a, b in load.spans():
        start, end = a.hour * 60 + a.minute, b.hour * 60 + b.minute
        if start <= minute < end if start < end else minute >= start or minute < end:
            return True
    return False


def trend_days(filled: dict[str, dict]) -> list[dict]:
    """Each filled day. One with some readings in every half hour had nothing to fill, so it counts as recorded."""
    return [
        {"d": day, "kwh": x["kwh"], "gbp": x["gbp"]} | ({"filled": True, "whole": x["whole"]} if x["slots"] else {})
        for day, x in filled.items()
    ]


def trend_hours(filled: dict[str, dict], have: set[str]) -> list[dict]:
    """The hours of filled days that ``have``, the recorded ones, lacks."""
    return [
        {"d": key, "kwh": kwh, "gbp": gbp, "filled": True, "whole": x["whole"]}
        for day, x in filled.items()
        for h, (kwh, gbp) in sorted(x["hours"].items())
        if (key := f"{day}T{h:02}") not in have
    ]
