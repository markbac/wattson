"""Spots a smart charge while it is happening.

Octopus makes the whole house cheap while it charges the car, but the list of those slots can arrive hours afterwards.
A charger such as Ohme knows at once: it is charging, and its mode says whether Octopus is in control. Charging in any
other mode ("max charge") is billed at the full rate outside the usual hours.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, tzinfo
from fnmatch import fnmatch

from .allocate import StepSeries
from .tariff import half_hour

MODE = "select.*ohme*_charge_mode"
SLOTS = "sensor.*ohme*_charge_slots"
SMART = "smart_charge"
CHARGING_W = 1000
HALF = timedelta(minutes=30)
KEEP = timedelta(days=3)
WARMING = timedelta(hours=1)
SPAN = re.compile(r"(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})")


def entities(states: list[dict]) -> tuple[str | None, str]:
    """The charger's mode selector, and its schedule as it stands."""
    mode = next((s["entity_id"] for s in states if fnmatch(s["entity_id"], MODE)), None)
    text = next((str(s["state"]) for s in states if fnmatch(s["entity_id"], SLOTS)), "")
    return mode, text


def used(power: StepSeries | None, modes: list[tuple[datetime, str]], start: datetime, now: datetime) -> set[datetime]:
    """Half hours since ``start`` in which the car charged with Octopus in control."""
    out = set()
    if power is None or not modes:
        return out
    modes = sorted(modes)
    t = start
    while t <= now:
        if power.at(t) >= CHARGING_W and mode_at(modes, t) == SMART:
            out.add(half_hour(t))
        t += timedelta(minutes=1)
    return out


def mode_at(modes: list[tuple[datetime, str]], t: datetime) -> str | None:
    """The mode at ``t``. Dropping offline for a moment doesn't change it."""
    last = None
    for at, value in modes:
        if at > t:
            break
        if value not in ("unavailable", "unknown"):
            last = value
    return last


def schedule(text: str, now: datetime, tz: tzinfo) -> list[tuple[datetime, datetime]]:
    """The slots of "22:00-05:13, 05:30-06:00" that are running or still to come, as real times.
    The text has no dates, but it runs in order from when the car was plugged in and isn't over yet. So it begins on
    the earliest day that leaves its end in the future."""
    found = [(time.fromisoformat(a), time.fromisoformat(b)) for a, b in SPAN.findall(text)]
    today = now.astimezone(tz).date()
    for first in (today - timedelta(days=1), today, today + timedelta(days=1)):
        day, out, last = first, [], None
        for start, end in found:
            if last is not None and start < last:
                day += timedelta(days=1)
            a = datetime.combine(day, start, tz)
            if end <= start:
                day += timedelta(days=1)
            out.append((a, datetime.combine(day, end, tz)))
            last = end
        if out and out[-1][1] > now:
            # The last is a short one before the car is needed, to warm it. Octopus doesn't make that one cheap.
            if len(out) > 1 and out[-1][1] - out[-1][0] <= WARMING:
                out.pop()
            return [(a, b) for a, b in out if b > now]
    return []


def spans(slots: set[datetime]) -> list[tuple[datetime, datetime]]:
    return [(t, t + HALF) for t in sorted(slots)]


def remember(old: list[str], new: set[datetime], now: datetime) -> list[str]:
    """Slots of the last three days, so costs stay right after a restart until the bill confirms them."""
    both = {datetime.fromisoformat(x) for x in old} | new
    return [t.isoformat() for t in sorted(both) if t > now - KEEP]
