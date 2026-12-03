"""Lights and other switched loads seen in Home Assistant.

Each light's wattage is learned from the meter: every time it switches on or off alone, the whole-house
reading should step by its wattage. The median of those steps is its estimate. While a light is on,
that much power is taken out of the signal and assigned to its category.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from datetime import datetime, timedelta
from statistics import median

from .models import Sample

KEEP = 40  # steps remembered per entity
MIN_STEPS = 4  # steps needed before an estimate is trusted
QUIET = timedelta(seconds=60)  # no other tracked switch may change this close to a step
SIDE = (timedelta(seconds=10), timedelta(seconds=40))  # readings used either side of a change

Changes = list[tuple[datetime, bool]]
Interval = tuple[datetime, datetime]


def intervals(changes: Changes, end: datetime) -> list[Interval]:
    """Periods when the entity was on, closing any still open at ``end``."""
    out, on_since = [], None
    for t, on in sorted(changes):
        if on and on_since is None:
            on_since = t
        elif not on and on_since is not None:
            out.append((on_since, t))
            on_since = None
    if on_since is not None and on_since < end:
        out.append((on_since, end))
    return out


def transitions(changes: Changes) -> list[tuple[datetime, bool]]:
    """Real switch-ons and switch-offs; repeats of the same state are dropped, as is the first state."""
    out, prev = [], None
    for t, on in sorted(changes):
        if prev is not None and on != prev:
            out.append((t, on))
        prev = on
    return out


def _median_between(samples: Sequence[Sample], times: list[datetime], a: datetime, b: datetime) -> float | None:
    i, j = bisect.bisect_left(times, a), bisect.bisect_right(times, b)
    return median(s.watts for s in samples[i:j]) if j > i else None


def steps(
    samples: Sequence[Sample], history: dict[str, Changes], since: datetime | None, until: datetime
) -> dict[str, list[float]]:
    """Meter steps at each entity's isolated switch-ons and switch-offs between ``since`` and ``until``,
    signed so that a step is positive for a load that draws power."""
    times = [s.at for s in samples]
    all_changes = sorted((t, eid) for eid, ch in history.items() for t, _ in transitions(ch))
    change_times = [t for t, _ in all_changes]
    out: dict[str, list[float]] = {}
    for eid, ch in history.items():
        for t, on in transitions(ch):
            if (since is not None and t <= since) or t > until:
                continue
            lo, hi = bisect.bisect_left(change_times, t - QUIET), bisect.bisect_right(change_times, t + QUIET)
            if any(other != eid for _, other in all_changes[lo:hi]):
                continue
            before = _median_between(samples, times, t - SIDE[1], t - SIDE[0])
            after = _median_between(samples, times, t + SIDE[0], t + SIDE[1])
            if before is None or after is None:
                continue
            out.setdefault(eid, []).append((after - before) if on else (before - after))
    return out


def remember(store: dict[str, list[float]], new: dict[str, list[float]]) -> None:
    for eid, vals in new.items():
        store[eid] = (store.get(eid, []) + [round(v, 1) for v in vals])[-KEEP:]


def estimate(store: dict[str, list[float]], eid: str) -> float | None:
    vals = store.get(eid) or []
    return max(0.0, median(vals)) if len(vals) >= MIN_STEPS else None


def category_series(
    on: dict[str, list[Interval]], watts: dict[str, float], category: dict[str, str]
) -> dict[str, list[tuple[datetime, float]]]:
    """Watts per category over time, as step points."""
    deltas: dict[str, dict[datetime, float]] = {}
    for eid, spans in on.items():
        w = watts.get(eid)
        if not w:
            continue
        d = deltas.setdefault(category[eid], {})
        for a, b in spans:
            d[a] = d.get(a, 0.0) + w
            d[b] = d.get(b, 0.0) - w
    out = {}
    for cat, d in deltas.items():
        level, pts = 0.0, []
        for t in sorted(d):
            level += d[t]
            pts.append((t, max(0.0, level)))
        out[cat] = pts
    return out
