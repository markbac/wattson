"""Keeps the prices up to date by itself.

The Octopus Energy integration in Home Assistant has the half-hourly rates for today and, from the afternoon or just
after midnight, tomorrow. Without it, the prices Octopus billed lately are used. Either way the result replaces the
tariff typed into the config file, which is only where things start.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from fnmatch import fnmatch
from pathlib import Path
from statistics import median

from .config import Tariff
from .meter import MeterDay
from .tariff import Rates, half_hour

log = logging.getLogger(__name__)
HALF = timedelta(minutes=30)
DAY_RATES = (
    "event.octopus_energy_electricity_*_current_day_rates",
    "event.octopus_energy_electricity_*_next_day_rates",
)
STANDING = "sensor.octopus_energy_electricity_*_current_standing_charge"
SAME = 0.05  # pence: closer than this is the same price


@dataclass(frozen=True, slots=True)
class Prices:
    """A day's prices: the full rate, the cheap rate and when it runs. On a flat tariff both are the same."""

    full_p: float
    cheap_p: float
    cheap_from: str
    cheap_to: str

    def same(self, other: Prices) -> bool:
        return (
            abs(self.full_p - other.full_p) < SAME
            and abs(self.cheap_p - other.cheap_p) < SAME
            and (self.cheap_from, self.cheap_to) == (other.cheap_from, other.cheap_to)
        )


def read_states(states: list[dict]) -> tuple[dict[datetime, float], float | None]:
    """Pence per kWh for each half hour Home Assistant knows, and the standing charge in pence a day."""
    slots, standing = {}, None
    for s in states:
        eid, attrs = s["entity_id"], s.get("attributes") or {}
        if "export" in eid or attrs.get("is_export"):
            continue
        if any(fnmatch(eid, p) for p in DAY_RATES):
            for r in attrs.get("rates") or []:
                a, b = datetime.fromisoformat(str(r["start"])), datetime.fromisoformat(str(r["end"]))
                p = float(r["value_inc_vat"]) * 100
                t = half_hour(a)
                while t < b and -100 < p < 200:
                    slots[t] = round(p, 3)
                    t += HALF
        elif fnmatch(eid, STANDING):
            try:
                value = float(s["state"]) * 100
            except ValueError:
                continue
            standing = round(value, 3) if 0 <= value < 500 else standing
    return slots, standing


def _clock(slot: int) -> str:
    return f"{slot // 2 % 24:02}:{slot % 2 * 30:02}"


def describe(slots: dict[datetime, float], day: date, tz: tzinfo) -> Prices | None:
    """The two prices of ``day`` and when the cheap one runs. None for a tariff that changes all day."""
    by_slot: dict[int, float] = {}
    for t, p in slots.items():
        local = t.astimezone(tz)
        if local.date() == day:
            by_slot[local.hour * 2 + local.minute // 30] = p
    if len(by_slot) < 46:
        return None
    full, cheap = max(by_slot.values()), min(by_slot.values())
    if any(min(abs(p - full), abs(p - cheap)) > SAME for p in by_slot.values()):
        return None
    if full - cheap < SAME:
        return Prices(full, full, "00:00", "00:00")
    start, length = _longest_run([by_slot.get(i, full) - cheap < SAME for i in range(48)])
    return Prices(full, cheap, _clock(start), _clock((start + length) % 48))


def _longest_run(cheap: list[bool]) -> tuple[int, int]:
    """Where the longest run of True starts, and its length, going round midnight."""
    best = (0, 0)
    for start in range(len(cheap)):
        n = 0
        while n < len(cheap) and cheap[(start + n) % len(cheap)]:
            n += 1
        if n > best[1]:
            best = (start, n)
    return best


def billed_prices(days: list[MeterDay]) -> list[dict]:
    """Each change of price in what Octopus billed: the day it began, and the full and cheap rates."""
    seen: list[tuple[date, float, float]] = []
    for d in days:
        prices = [
            (r.pence - r.ev_pence) / (r.kwh - r.ev_kwh)
            for r in d.rows
            if r.pence is not None and r.kwh - r.ev_kwh > 0.05
        ]
        if len(prices) < 20:
            continue
        middle = (max(prices) + min(prices)) / 2
        high, low = [p for p in prices if p >= middle], [p for p in prices if p < middle]
        seen.append((d.day, median(high), median(low) if low else median(high)))
    out: list[dict] = []
    for i, (day, full, cheap) in enumerate(seen):
        last = out[-1] if out else None
        if last and abs(full - last["full_p"]) < 0.2 and abs(cheap - last["cheap_p"]) < 0.2:
            continue
        # A day with an odd half hour isn't a new price: the next day has to agree.
        after = seen[i + 1] if i + 1 < len(seen) else None
        if last and (after is None or abs(after[1] - full) > 0.2 or abs(after[2] - cheap) > 0.2):
            continue
        out.append({"from": day.isoformat(), "full_p": round(full, 2), "cheap_p": round(cheap, 2)})
    return out


class TariffWatch:
    def __init__(self, path: Path, tariff: Tariff, rates: Rates, tz: tzinfo):
        self.path, self.tariff, self.rates, self.tz = path, tariff, rates, tz
        self.slots: dict[datetime, float] = {}
        self.source = "config"
        self.coming: dict | None = None  # a change known about for tomorrow
        self.change: dict | None = None  # the last change made
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            for k, v in raw["tariff"].items():
                setattr(tariff, k, v)
            self.source, self.change = raw["source"], raw.get("change")

    @property
    def following(self) -> bool:
        return self.source == "home_assistant"

    def current(self) -> Prices:
        t = self.tariff
        return Prices(t.peak_p, t.offpeak_p, t.offpeak_start, t.offpeak_end)

    def follow(self, states: list[dict], now: datetime) -> None:
        """Take the prices Home Assistant has."""
        slots, standing = read_states(states)
        if not slots:
            return
        self.slots = {t: p for t, p in (self.slots | slots).items() if t > now - timedelta(days=3)}
        self.rates.update([(t, t + HALF, p) for t, p in self.slots.items()])
        today = now.astimezone(self.tz).date()
        prices, after = (describe(self.slots, today + timedelta(days=i), self.tz) for i in (0, 1))
        if prices is not None:
            # A smart charge can make more of one day cheap, so the usual hours are those cheap on both.
            if (
                after is not None
                and abs(prices.full_p - after.full_p) < SAME
                and abs(prices.cheap_p - after.cheap_p) < SAME
            ):
                prices = min((prices, after), key=_hours)
            self._apply(prices, standing, "home_assistant", today)
        self.coming = None
        if prices is not None and after is not None:
            moved = abs(after.full_p - prices.full_p) >= SAME or abs(after.cheap_p - prices.cheap_p) >= SAME
            if moved:
                self.coming = {
                    "from": (today + timedelta(days=1)).isoformat(),
                    "old": asdict(prices),
                    "new": asdict(after),
                }

    def learn(self, elec: list[MeterDay]) -> None:
        """Without Home Assistant's rates, take what Octopus billed last."""
        if self.following:
            return
        history = billed_prices(elec[-21:])
        if not history:
            return
        last, now = history[-1], self.current()
        found = Prices(last["full_p"], last["cheap_p"], now.cheap_from, now.cheap_to)
        standing = elec[-1].standing
        if abs(found.full_p - now.full_p) > 0.2 or abs(found.cheap_p - now.cheap_p) > 0.2:
            self._apply(found, round(standing, 2) or None, "billed", date.fromisoformat(last["from"]))

    def _apply(self, p: Prices, standing: float | None, source: str, day: date) -> None:
        t, old = self.tariff, self.current()
        standing = t.standing_p_per_day if standing is None else standing
        if old.same(p) and abs(standing - t.standing_p_per_day) < SAME and source == self.source:
            return
        # Small differences are only the config file's rounding, not news.
        if abs(old.full_p - p.full_p) >= SAME or abs(old.cheap_p - p.cheap_p) >= SAME:
            self.change = {"from": day.isoformat(), "old": asdict(old), "new": asdict(p)}
            log.info("Prices are now %.2fp and %.2fp per kWh", p.full_p, p.cheap_p)
        t.peak_p, t.offpeak_p, t.offpeak_start, t.offpeak_end = p.full_p, p.cheap_p, p.cheap_from, p.cheap_to
        t.standing_p_per_day, self.source = standing, source
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        data = {"tariff": asdict(self.tariff), "source": self.source, "change": self.change}
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def _hours(p: Prices) -> int:
    """How many half hours the cheap rate runs for."""
    a, b = (time.fromisoformat(x) for x in (p.cheap_from, p.cheap_to))
    return ((b.hour * 2 + b.minute // 30) - (a.hour * 2 + a.minute // 30)) % 48


def in_usual_hours(tariff: Tariff, t: datetime, tz: tzinfo) -> bool:
    """Whether ``t`` is in the cheap hours that come every night."""
    local = t.astimezone(tz).time()
    start, end = time.fromisoformat(tariff.offpeak_start), time.fromisoformat(tariff.offpeak_end)
    return local >= start or local < end if start > end else start <= local < end
