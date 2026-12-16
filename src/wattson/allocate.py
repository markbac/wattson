"""Split each reading across categories.

Order of allocation for every 10-second sample:
1. Known loads (plugs, EV charger) take exactly what their sensors report.
2. The always-on floor takes up to its level.
3. Classified switch-on events take their step size.
4. Background takes the slow-moving level of what remains (rolling minimum).
5. Anything left over is unidentified.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from datetime import datetime, timedelta

from .detect import find_events
from .models import Allocation, Event, Sample

BACKGROUND_WINDOW = 30  # samples either side (5 minutes at 10 s)


class StepSeries:
    """A sensor history held as last-value-wins steps."""

    def __init__(self, points: Sequence[tuple[datetime, float]]):
        pts = sorted(points)
        self._t = [p[0] for p in pts]
        self._v = [p[1] for p in pts]

    def at(self, t: datetime) -> float:
        i = bisect.bisect_right(self._t, t) - 1
        return self._v[i] if i >= 0 else 0.0


class SumSeries:
    """Several series read as one."""

    def __init__(self, *parts):
        self._parts = parts

    def at(self, t: datetime) -> float:
        return sum(p.at(t) for p in self._parts)


def residual_samples(samples: Sequence[Sample], known: dict[str, StepSeries]) -> list[Sample]:
    """Whole-house watts minus every known load."""
    out = []
    for s in samples:
        k = sum(series.at(s.at) for series in known.values())
        out.append(Sample(s.at, max(0.0, s.watts - k)))
    return out


def learn_floor(samples: Sequence[Sample], percentile: float = 0.01) -> float:
    """Estimate the always-on level as a low percentile of the residual."""
    vals = sorted(s.watts for s in samples)
    if not vals:
        return 0.0
    return vals[int(percentile * (len(vals) - 1))]


def allocate(
    samples: Sequence[Sample],
    events: Sequence[Event],
    known: dict[str, StepSeries],
    floor_w: float,
) -> list[Allocation]:
    known_cat = {name: name for name in known}  # series are keyed by category
    by_time: dict[datetime, list[Event]] = {}
    for e in events:
        if not e.category:
            continue
        t = e.start
        while t < e.end:
            by_time.setdefault(t, []).append(e)
            t += timedelta(seconds=10)

    staged: list[tuple[Allocation, float]] = []
    for s in samples:
        a = Allocation(at=s.at, total=s.watts)
        remaining = s.watts
        for name, series in known.items():
            w = min(series.at(s.at), remaining)
            a.parts[known_cat[name]] = a.parts.get(known_cat[name], 0.0) + w
            remaining -= w
        base = min(floor_w, remaining)
        a.parts["always_on"] = base
        remaining -= base
        for e in sorted(by_time.get(s.at, []), key=lambda e: -e.watts):
            w = min(e.watts, remaining)
            a.parts[e.category] = a.parts.get(e.category, 0.0) + w
            remaining -= w
        staged.append((a, remaining))

    rem = [r for _, r in staged]
    result = []
    for i, (a, r) in enumerate(staged):
        bg = min(rem[max(0, i - BACKGROUND_WINDOW) : i + BACKGROUND_WINDOW + 1])
        a.parts["background"] = bg
        a.parts["unidentified"] = r - bg
        result.append(a)
    return result


def run(
    samples: Sequence[Sample],
    known: dict[str, StepSeries],
    floor_w: float | None,
    rules,
    tz,
    runs: Sequence[tuple[datetime, str, str]] = (),
):
    """Convenience wrapper: residual → events → classify → allocate. ``runs`` are appliance runs that began,
    as (start, name, category), for naming their heating."""
    from .detect import appliance_heating, classify, scheduled_events

    resid = residual_samples(samples, known)
    floor = floor_w if floor_w is not None else learn_floor(resid)
    # Pretend the window opens at the always-on level, so a load already running is still detected.
    lead = [Sample(resid[0].at - timedelta(seconds=10), floor)] if resid else []
    events = classify(find_events(lead + resid, rules.min_step_w), rules, tz)
    appliance_heating(events, runs)
    events += scheduled_events(resid, rules.scheduled, tz)
    return allocate(samples, events, known, floor), events, floor
