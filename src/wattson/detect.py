"""Find switch-on events in a power signal and classify them by size, duration and time of day."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, tzinfo
from statistics import median

from .config import Rules
from .models import Event, Sample

STEP = timedelta(seconds=10)
MAX_GAP_S = 30  # a gap longer than this ends an event (missing readings)


def find_events(samples: Sequence[Sample], min_step_w: float) -> list[Event]:
    """Detect rises of at least ``min_step_w`` and follow each until it falls back halfway."""
    events: list[Event] = []
    i = 1
    n = len(samples)
    while i < n - 1:
        cur = samples[i]
        base = min(s.watts for s in samples[max(0, i - 3) : i])
        step = cur.watts - base
        contiguous = (cur.at - samples[i - 1].at).total_seconds() <= 20
        if step >= min_step_w and contiguous:
            threshold = base + step * 0.5
            j = i
            vals: list[float] = []
            while (
                j < n
                and samples[j].watts > threshold
                and (j == i or (samples[j].at - samples[j - 1].at).total_seconds() <= MAX_GAP_S)
            ):
                vals.append(samples[j].watts)
                j += 1
            events.append(Event(start=cur.at, end=samples[j - 1].at + STEP, watts=median(vals) - base))
            i = j
        else:
            i += 1
    return events


def _in_hours(hour: int, span: tuple[int, int]) -> bool:
    start, end = span
    return start <= hour < end if start < end else hour >= start or hour < end


def classify(events: list[Event], rules: Rules, tz: tzinfo) -> list[Event]:
    """Set ``category`` on each event. Unmatched events keep ``None`` and fall into 'unidentified'."""
    rhythmic = _rhythmic(events)
    for e in events:
        hour = e.start.astimezone(tz).hour
        w, s = e.watts, e.seconds
        if w >= rules.ev_min_w:
            e.category = "ev"
        elif w >= rules.late_night_min_w and s >= rules.late_night_min_s and _in_hours(hour, rules.late_night_hours):
            e.category = "late_night"
        elif rules.kettle_min_w <= w < rules.kettle_max_w and rules.kettle_min_s <= s <= rules.kettle_max_s:
            # Oven and hob elements cycle on a thermostat rhythm; a kettle boils once.
            e.category = "cooking" if id(e) in rhythmic else "kettle"
        elif w >= rules.cooking_min_w and s <= rules.cooking_max_s and _in_hours(hour, rules.cooking_hours):
            e.category = "cooking"
        else:
            e.category = None
    return events


def _rhythmic(events: Sequence[Event], min_chain: int = 3, max_gap_s: float = 300, tol_w: float = 150) -> set[int]:
    """Ids of events in a chain of at least ``min_chain`` similar-sized events, each starting
    within ``max_gap_s`` of the previous one: the signature of a thermostat cycling."""
    ordered = sorted(events, key=lambda e: e.start)
    marked: set[int] = set()
    for i, first in enumerate(ordered):
        chain = [first]
        for other in ordered[i + 1 :]:
            gap = (other.start - chain[-1].start).total_seconds()
            if gap > max_gap_s:
                break
            if abs(other.watts - first.watts) <= tol_w:
                chain.append(other)
        if len(chain) >= min_chain:
            marked.update(id(e) for e in chain)
    return marked


def kettle_boils(events: Sequence[Event], since: datetime | None = None) -> int:
    return sum(1 for e in events if e.category == "kettle" and (since is None or e.start >= since))
