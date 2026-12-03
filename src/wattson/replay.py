"""Work out past days from saved 10-second readings, so the dashboard and averages don't start empty.

    python -m wattson.replay FOLDER

FOLDER holds JSON files, each a list of [time, watts]. Days already on record are left alone. Stop Wattson first:
both write to the same files.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, switches
from .allocate import run
from .ambient import Ambient
from .hastats import HAStats
from .homeassistant import HomeAssistant
from .ledger import Ledger
from .meter import MeterStore
from .models import Sample
from .tariff import Rates
from .tempest import Reading, Weather
from .timeline import Timeline

log = logging.getLogger("wattson.replay")
MARGIN = timedelta(hours=3)  # readings either side of a day, so loads that cross midnight are seen whole


def load_samples(folder: Path) -> list[Sample]:
    seen: dict[datetime, float] = {}
    for path in sorted(folder.glob("*.json")):
        for t, w in json.loads(path.read_text(encoding="utf-8")):
            seen[datetime.fromisoformat(t)] = float(w)
    return [Sample(t, w) for t, w in sorted(seen.items())]


def replay(s, samples: list[Sample], rates: Rates, amb: Ambient, known_series=None) -> list[str]:
    """Record every whole day in ``samples`` that isn't on record yet. Returns the days added."""
    tz = rates.tz
    ledger = Ledger(s.state_dir / "state.json", tz)
    timeline = Timeline(s.state_dir / "days", tz)
    current = {d.day for d in (ledger.state.today, ledger.state.yesterday) if d}
    have = {h["day"] for h in ledger.history} | current
    floor = s.always_on_w or ledger.state.floor_w
    added = []
    for d in sorted({x.at.astimezone(tz).date() for x in samples}):
        key = d.isoformat()
        if key in have and key in timeline.days() or (current and key >= max(current)):
            continue
        start = datetime.combine(d, time(), tz).astimezone(UTC)
        end = datetime.combine(d + timedelta(days=1), time(), tz).astimezone(UTC)
        near = [x for x in samples if start - MARGIN <= x.at < end + MARGIN]
        if sum(1 for x in near if start <= x.at < end) < 0.9 * 8640:
            continue
        known = known_series(start - MARGIN, end + MARGIN) if known_series else {}
        allocations, events, _ = run(near, known, floor, s.rules, tz)
        allocations = [a for a in allocations if start <= a.at < end]
        with tempfile.TemporaryDirectory() as tmp:
            one = Ledger(Path(tmp) / "state.json", tz)
            one.add(allocations, [e for e in events if start <= e.start < end], rates, amb)
        day = one.state.today
        if key not in timeline.days():
            timeline.add(allocations, rates, [day])
        if key not in have:
            day.slots = {}
            ledger.history.append(asdict(day))
            added.append(key)
    ledger.history.sort(key=lambda h: h["day"])
    ledger.save_history()
    return added


def relearn_lights(s, samples: list[Sample], ha: HomeAssistant, tz) -> tuple[int, int]:
    """Learn light wattages, and how long lights were on, from the days Home Assistant still has in detail.
    Returns how many switchings and days were added."""
    ledger = Ledger(s.state_dir / "state.json", tz)
    rules = ha.switched_entities(s.switched_loads)
    category = {eid: r.category for eid, r in rules.items()}
    have = {o.get("t") for o in ledger.state.light_steps}
    steps, filled = [], 0
    by_day = {h["day"]: h for h in ledger.history}
    for d in sorted({x.at.astimezone(tz).date() for x in samples}):
        start = datetime.combine(d, time(), tz).astimezone(UTC)
        end = datetime.combine(d + timedelta(days=1), time(), tz).astimezone(UTC)
        history = ha.on_off_history(sorted(rules), start, end)
        if not any(len(ch) > 1 for ch in history.values()):
            continue
        near = [x for x in samples if start <= x.at < end]
        steps += [o for o in switches.steps(near, history, None, near[-1].at) if o["t"] not in have]
        rec = by_day.get(d.isoformat())
        if rec is not None and not rec["switches"]:
            one = Ledger(s.state_dir / "unused.json", tz)
            on = {eid: switches.intervals(ch, end) for eid, ch in history.items()}
            one.add_switches(on, {}, category, start, end)
            if one.state.today is not None and one.state.today.day == rec["day"]:
                rec["switches"] = one.state.today.switches
                filled += 1
    ledger.state.light_steps = sorted(
        switches.remember(steps, ledger.state.light_steps), key=lambda o: o.get("t") or "9999"
    )
    ledger.save()
    ledger.save_history()
    return len(steps), filled


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    s = config.load()
    tz = ZoneInfo(s.timezone)
    samples = load_samples(Path(sys.argv[1]))
    if not samples:
        raise SystemExit("No readings found.")
    rates = Rates(s.tariff, tz)
    rates.billed = MeterStore(s.state_dir / "meter.json", tz).billed_rates(samples[0].at - timedelta(days=1))
    ha = HomeAssistant(s.ha_url, s.ha_token)
    place = ha.config()
    amb = Ambient(tz, place.get("latitude"), place.get("longitude"), heating_base_c=s.heating_base_c)
    if eid := s.house.outdoor_temperature:
        stats = HAStats(s.ha_url, s.ha_token)
        stats.refresh([eid], datetime.now(UTC))
        # Hourly averages, repeated through the hour so every reading has one close by.
        amb.weather = Weather(
            [Reading(t + timedelta(minutes=m), v, None) for t, v in stats.means[eid].items() for m in range(0, 60, 10)]
        )
    added = replay(s, samples, rates, amb, lambda a, b: ha.known_series(s.known_loads, a, b))
    log.info("Learned from %d light switchings and filled in lights for %d days", *relearn_lights(s, samples, ha, tz))
    log.info("Added %d days%s", len(added), f": {added[0]} to {added[-1]}" if added else "")


if __name__ == "__main__":
    main()
