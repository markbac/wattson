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
    kitchen: list[Event] = []
    for e in events:
        hour = e.start.astimezone(tz).hour
        w, s = e.watts, e.seconds
        if w >= rules.ev_min_w:
            e.category = "ev"
        elif w >= rules.late_night_min_w and s >= rules.late_night_min_s and _in_hours(hour, rules.late_night_hours):
            e.category = "late_night"
        elif s <= rules.cooking_burst_max_s:
            kitchen.append(e)
    for group in _groups(kitchen, rules.cooking_gap_s):
        # A kettle boiled while something cooks: the right size and length, and not part of a rhythm.
        boils = [e for e in group if 2400 <= e.watts <= 2700 and 60 <= e.seconds <= rules.kettle_max_s]
        boils = [e for e in boils if id(e) not in rhythmic]
        cooking = [e for e in group if all(e is not b for b in boils)]
        session = _is_session(cooking)
        appliance = _appliance(cooking, rhythmic) if session else None
        # A heater holding a room's temperature, such as an oil radiator, at any hour.
        cycling = _cycling_heater(cooking, rhythmic) if session and not appliance else []
        if cycling:
            for e in cycling:
                e.category, e.session = "heating", cycling[0].start  # one entry in the list
            for e in cooking:
                if e.category is None:
                    _classify_alone(e, rules, tz)
            for e in boils:
                e.category = "kettle"
        elif session and _in_hours(cooking[0].start.astimezone(tz).hour, rules.cooking_hours):
            for e in cooking:
                e.category, e.appliance, e.session = "cooking", appliance, cooking[0].start
            for e in boils:
                e.category = "kettle"
        else:
            for e in group:
                _classify_alone(e, rules, tz)
    return events


def _classify_alone(e: Event, rules: Rules, tz: tzinfo) -> None:
    w, s = e.watts, e.seconds
    if rules.kettle_min_w <= w < rules.kettle_max_w and rules.kettle_min_s <= s <= rules.kettle_max_s:
        e.category = "kettle"
    elif (
        w >= rules.cooking_min_w
        and 30 <= s <= rules.cooking_max_s  # a blip is a motor starting, not a meal
        and _in_hours(e.start.astimezone(tz).hour, rules.cooking_hours)
    ):
        e.category = "cooking"
        e.appliance = "microwave" if _like_microwave(e) else None


def _groups(events: Sequence[Event], max_gap_s: float) -> list[list[Event]]:
    """Runs of events with no more than ``max_gap_s`` between one ending and the next starting."""
    out: list[list[Event]] = []
    for e in sorted(events, key=lambda e: e.start):
        if out and (e.start - out[-1][-1].end).total_seconds() <= max_gap_s:
            out[-1].append(e)
        else:
            out.append([e])
    return out


def _is_session(events: Sequence[Event]) -> bool:
    """An oven or hob switches its element on and off for as long as it is in use."""
    return len(events) >= 3 and (events[-1].end - events[0].start).total_seconds() >= 300


def _like_microwave(e: Event) -> bool:
    return 1000 <= e.watts <= 2000 and 30 <= e.seconds <= 360


def _appliance(events: Sequence[Event], rhythmic: set[int]) -> str | None:
    """What a cooking session most looks like. None when it could be several things."""
    oven = sum(1 for e in events if id(e) in rhythmic and 2000 <= e.watts <= 2700 and 40 <= e.seconds <= 200) >= 3
    # Induction hobs simmer in pulses of a few seconds. More than one ring draws more than an oven does.
    hob = sum(1 for e in events if e.seconds <= 20) >= 4 or any(e.watts > 2900 and e.seconds >= 60 for e in events)
    if oven or hob:
        return "oven and hob" if oven and hob else "oven" if oven else "hob"
    # Microwaves run for a couple of minutes at a time, perhaps a few times over.
    brief = all(e.seconds <= 360 and e.watts <= 2000 for e in events)
    if brief and len(events) <= 5 and sum(map(_like_microwave, events)) >= len(events) - 1:
        return "microwave"
    return None


def _cycling_heater(events: Sequence[Event], rhythmic: set[int]) -> list[Event]:
    """The bursts of a heater of about 1.1 kW holding a temperature, such as an oil radiator: under a minute or so
    on, a few minutes off, many times over. Too small for an oven, too regular for a microwave. Empty if that is not
    what this is."""
    size = [e for e in events if 950 <= e.watts <= 1250]
    pulses = [e for e in size if id(e) in rhythmic and 20 <= e.seconds <= 90]
    return size if len(pulses) >= 4 and len(size) > len(events) / 2 else []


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
