"""Household insights from months of settled gas and electricity use, temperatures and grid carbon.

Everything here works on daily or hourly figures, so it is worked out once an hour, not on every poll.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, tzinfo
from fnmatch import fnmatch
from math import isfinite
from statistics import mean, median, pstdev

from . import sun
from .analytics import fit_line
from .appliances import LOOK_BACK, ApplianceLog, summary
from .cars import CarLog
from .config import Settings
from .devices import DeviceStore, find, over_time, signal_choices, switchables, typical, usage
from .hastats import HAStats
from .heating import DayTemps, HeatModel, degree_days
from .homeassistant import HomeAssistant
from .ledger import Day
from .meter import MeterDay, MeterStore
from .octopus import HalfHour, Octopus
from .tariff import Rates
from .timeline import Timeline
from .weather import Hour, OpenMeteo, daily_weather

log = logging.getLogger(__name__)
HOUR = timedelta(hours=1)
GAS_RATE = "sensor.octopus_energy_gas_*_current_rate"
Insights = dict[str, tuple[float | str | None, dict]]

GAS_G_PER_KWH = 183.0  # gCO2e from burning 1 kWh of natural gas (UK government factor)
MODEL_DAYS = 365
DEVICE_HISTORY = timedelta(days=400)
MIN_MODEL_DAYS = 14
WHOLE_YEAR = 330
HEATING_OFF_KWH = 0.2  # gas in an hour below which the heating is off
HEATING_HARD = 0.6  # share of the boiler's busiest hours above which it is heating the house hard
BALANCE_C = [8 + i / 2 for i in range(21)]  # 8 to 18 °C
MIN_HOURS = 20  # hours of evidence a room needs
REFERENCE_GAP = 12.0  # °C between inside and outside that cooling times are quoted for


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(x, nd)


def day_temperatures(outdoor: dict[datetime, float], tz: tzinfo) -> DayTemps:
    """Hourly temperatures for each local day with a nearly full set of them."""
    by_day: DayTemps = defaultdict(list)
    for t, temp in outdoor.items():
        by_day[t.astimezone(tz).date()].append(temp)
    return {d: v for d, v in by_day.items() if len(v) >= 20}


def unit_price(days: list[MeterDay], n: int = 14) -> float | None:
    """Average pence per kWh over the last ``n`` days that have costs."""
    priced = [d for d in days if d.pence is not None and d.kwh > 0][-n:]
    return sum(d.pence for d in priced) / sum(d.kwh for d in priced) if priced else None


def fixed_gas_price(states: list[dict], last: float | None) -> float | None:
    """Pence per kWh when the gas tariff has "fix" in its name, as Octopus's fixed tariffs do; None for any other.
    ``last`` is kept while Home Assistant can't say."""
    for s in states:
        tariff = (s.get("attributes") or {}).get("tariff")
        if not tariff or not fnmatch(s["entity_id"], GAS_RATE):
            continue
        if "fix" not in str(tariff).lower():
            return None
        try:
            price = float(s["state"]) * 100
        except ValueError:  # unavailable or unknown
            continue
        if isfinite(price) and price > 0:
            return price
    return last


# Gas and the weather


def gas_model(gas: list[MeterDay], temps: DayTemps) -> dict | None:
    """Daily gas = base + slope * degree days. The base is hot water and cooking; the slope is heating.
    The temperature below which the house needs heating differs between houses, so the best fit picks it."""
    days = [d for d in gas[-MODEL_DAYS:] if d.day in temps]
    if len(days) < MIN_MODEL_DAYS:
        return None
    best = None
    for balance in BALANCE_C:
        pts = [(degree_days(temps[d.day], balance), d.kwh) for d in days]
        line = fit_line(pts)
        if line and line["slope"] > 0 and line["base"] >= 0 and (best is None or line["r2"] > best["r2"]):
            resid = [y - line["base"] - line["slope"] * x for x, y in pts]
            best = {**line, "balance": balance, "sigma": pstdev(resid), "days": len(pts)}
    return best


def expected_gas(model: dict, temps: list[float]) -> float:
    return model["base"] + model["slope"] * degree_days(temps, model["balance"])


def _level(pairs: list[tuple[float, float]], n: int = 28) -> float:
    """How the house has run lately against its model, to carry forward, from (used, expected) each day. Halfway,
    because in past months going all the way did worse than half."""
    recent = pairs[-n:]
    expected = sum(e for _, e in recent)
    if len(recent) < 14 or expected <= 0:
        return 1.0
    return max(0.7, min(1.3, 1 + 0.5 * (sum(k for k, _ in recent) / expected - 1)))


def gas_level(model: dict, gas: list[MeterDay], temps: DayTemps) -> float:
    return _level([(d.kwh, expected_gas(model, temps[d.day])) for d in gas if d.day in temps])


class GasForecast:
    """What a day's gas should be. Goes by temperature, wind speed, sunshine and the day before where the weather
    service covers the day and those clearly matter to this house; otherwise by temperature alone."""

    def __init__(self, gas: list[MeterDay], temps: DayTemps, weather: dict[date, Hour] | None = None):
        self.simple = gas_model(gas, temps)
        self.level = gas_level(self.simple, gas, temps) if self.simple else 1.0
        self.heat: HeatModel | None = None
        if self.simple and weather:
            year = gas[-MODEL_DAYS:]
            self.heat = HeatModel.fit(year, temps, weather, self.simple["balance"])
        if self.heat:
            known = [d for d in gas if d.day in temps and d.day in weather]
            self.heat_level = _level([(d.kwh, self.heat.expect(d.day, temps, weather)) for d in known])

    def covers(self, d: date, weather: dict[date, Hour] | None) -> bool:
        return self.heat is not None and bool(weather) and d in weather

    def expect(self, d: date, temps: DayTemps, weather: dict[date, Hour] | None = None) -> float:
        if self.covers(d, weather):
            return self.heat_level * self.heat.expect(d, temps, weather)
        return self.level * expected_gas(self.simple, temps[d])


def gas_insights(gas: list[MeterDay], temps: DayTemps, efficiency: float, gas_price: float | None = None) -> Insights:
    out: Insights = {}
    model = gas_model(gas, temps)
    if not model:
        return out
    price = gas_price or unit_price(gas)
    out["gas_per_degree"] = (
        round(model["slope"], 2),
        {
            "hot_water_and_cooking_kwh_per_day": _r(model["base"], 1),
            "cost_per_degree_gbp": _r(model["slope"] * price / 100) if price else None,
            "heat_loss_w_per_degree": round(model["slope"] * efficiency * 1000 / 24),
            "heating_needed_below_c": model["balance"],
            "r2": _r(model["r2"]),
            "days": model["days"],
        },
    )
    # Judge the latest day against the days before it.
    last = next((d for d in reversed(gas) if d.day in temps), None)
    before = gas_model([d for d in gas if last and d.day < last.day], temps)
    if last and before:
        expected = expected_gas(before, temps[last.day])
        out["gas_vs_weather"] = (
            _r(100 * (last.kwh - expected) / expected, 1) if expected > 0 else None,
            {
                "day": last.day.isoformat(),
                "actual_kwh": _r(last.kwh, 1),
                "expected_kwh": _r(expected, 1),
                "mean_temperature": _r(mean(temps[last.day]), 1),
                "unusual": abs(last.kwh - expected) > 2 * before["sigma"],
            },
        )
    # A thermostat 1 °C lower takes one degree day off every day the heating runs. Counting those days needs
    # every season: a summer's worth of readings would say the heating hardly runs.
    if price and len(gas) >= WHOLE_YEAR:
        year = gas[-365:]
        heating = sum(1 for d in year if d.kwh > model["base"] + model["slope"])
        per_year = heating * 365 / len(year)
        out["thermostat_saving"] = (
            round(model["slope"] * per_year * price / 100),
            {
                "kwh_per_year": round(model["slope"] * per_year),
                "heating_days_per_year": round(per_year),
                "based_on_days": len(year),
            },
        )
    return out


# Rooms


def hourly(rows: list[HalfHour]) -> dict[datetime, float]:
    """kWh in each hour that has both its half hours."""
    out: dict[datetime, list[float]] = defaultdict(list)
    for r in rows:
        out[r.at.replace(minute=0)].append(r.kwh)
    return {t: sum(v) for t, v in out.items() if len(v) == 2}


def room_warmth(
    temps: dict[datetime, float], outdoor: dict[datetime, float], gas: dict[datetime, float], is_dark=None
) -> dict:
    """How fast a room cools with the heating off, and warms with it on."""
    num = den = 0.0
    cooling_hours, gains = 0, []
    # Short burns heat the water or top up the radiators; only hard ones show how fast a room warms.
    busy = sorted(gas.values())
    hard = HEATING_HARD * busy[int(0.98 * len(busy))] if busy else 0.0
    for t, gas_now in gas.items():
        a, b = temps.get(t), temps.get(t + HOUR)
        if a is None or b is None:
            continue
        if gas_now >= max(hard, 1.0):
            gains.append(b - a)
        if t not in outdoor:
            continue
        around = [gas.get(t - 2 * HOUR), gas.get(t - HOUR), gas_now, gas.get(t + HOUR)]
        gap = a - outdoor[t]
        if None not in around and max(around) < HEATING_OFF_KWH and gap > 3 and (is_dark is None or is_dark(t)):
            # Newton's law of cooling: the drop in an hour is proportional to the gap with outside.
            num += gap * (a - b)
            den += gap * gap
            cooling_hours += 1
    rate = num / den if cooling_hours >= MIN_HOURS and num > 0 else None
    gain = mean(gains) if len(gains) >= MIN_HOURS else None
    return {
        "hours_to_lose_1c": _r(1 / (rate * REFERENCE_GAP), 1) if rate else None,
        "warms_c_per_heated_hour": _r(gain),
        "hours_to_gain_1c": _r(1 / gain, 1) if gain and gain > 0.05 else None,
        "cooling_hours_seen": cooling_hours,
        "heated_hours_seen": len(gains),
    }


def room_insights(
    rooms: dict[str, dict[datetime, float]],
    outdoor: dict[datetime, float],
    gas: dict[datetime, float],
    now: datetime,
    is_dark=None,
) -> Insights:
    detail = {}
    for name, temps in rooms.items():
        if not temps:
            continue
        recent = [v for t, v in temps.items() if t > now - timedelta(days=30)]
        latest = max(temps)
        detail[name] = {
            "latest_c": _r(temps[latest], 1) if now - latest < timedelta(hours=6) else None,
            "average_30d_c": _r(mean(recent), 1) if recent else None,
            "lowest_30d_c": _r(min(recent), 1) if recent else None,
            **room_warmth(temps, outdoor, gas, is_dark),
        }
    if not detail:
        return {}
    cool = [x["hours_to_lose_1c"] for x in detail.values() if x["hours_to_lose_1c"]]
    warm = [x["hours_to_gain_1c"] for x in detail.values() if x["hours_to_gain_1c"]]
    now_c = [x["latest_c"] for x in detail.values() if x["latest_c"] is not None]
    return {
        "indoor_temperature": (_r(mean(now_c), 1) if now_c else None, {"rooms": detail}),
        "cooling_time": (
            _r(median(cool), 1) if cool else None,
            {
                "degrees_warmer_than_outside": REFERENCE_GAP,
                "rooms": {n: x["hours_to_lose_1c"] for n, x in detail.items()},
            },
        ),
        "warm_up_time": (
            _r(median(warm), 1) if warm else None,
            {"rooms": {n: x["hours_to_gain_1c"] for n, x in detail.items()}},
        ),
    }


# Electricity


def base_load_insights(elec: list[MeterDay], price: float | None) -> Insights:
    """The lowest the house drops to each day, and whether that has crept up."""
    lows = [mean(sorted(r.kwh for r in d.rows)[:3]) * 2000 for d in elec]
    recent, before = lows[-7:], lows[-35:-7]
    if len(recent) < 7 or len(before) < 14:
        return {}
    level, usual = median(recent), median(before)
    change = level - usual
    limit = max(25.0, 0.15 * usual)
    # Most days of the week have to be up, so a few days with visitors don't count.
    rising = change > limit and sum(1 for w in recent if w - usual > limit) >= 5
    return {
        "base_load_change": (
            round(change),
            {
                "base_load_w": round(level),
                "usual_w": round(usual),
                "cost_per_year_gbp": round(change / 1000 * 8766 * price / 100) if price else None,
            },
        ),
        "base_load_rising": ("ON" if rising else "OFF", {"threshold_w": round(limit)}),
    }


def full_price_insights(elec: list[MeterDay], ledger_days: list[Day], rates: Rates) -> Insights:
    """Electricity other than the car that was used at the full rate in the last 30 days."""
    days = [d for d in elec[-30:] if d.pence is not None]
    cut = (rates.fallback.peak_p + rates.fallback.offpeak_p) / 2
    kwh = pence = home = 0.0
    by_hour = [0.0] * 24
    for d in days:
        for r in d.rows:
            k, p = r.kwh - r.ev_kwh, r.pence - r.ev_pence
            home += k
            if k > 0 and p / k > cut:
                kwh += k
                pence += p
                by_hour[r.at.astimezone(rates.tz).hour] += k
    if not home:
        return {}
    diff = pence / kwh - rates.fallback.offpeak_p if kwh else 0.0
    cats: dict[str, float] = defaultdict(float)
    for d in ledger_days[-30:]:
        for c, k in d.peak_kwh.items():
            if c != "ev":
                cats[c] += k
    busiest = sorted(range(24), key=lambda h: -by_hour[h])[:3]
    return {
        "full_price_cost": (
            round(pence / 100, 2),
            {
                "days": len(days),
                "kwh": _r(kwh, 1),
                "share_of_house_use": _r(100 * kwh / home, 1),
                "saving_per_kwh_moved_p": _r(diff, 1),
                "saving_if_10_percent_moved_gbp": _r(0.1 * kwh * diff / 100),
                "busiest_hours": [f"{h:02}:00" for h in sorted(busiest)],
                "kwh_by_category": {c: _r(k, 1) for c, k in sorted(cats.items(), key=lambda kv: -kv[1])},
            },
        )
    }


# Single uses: a car charge, a wash


def sessions(use: list[tuple[datetime, float, float]], step: timedelta, gap: timedelta, min_kwh: float) -> list[dict]:
    """Group (time, kWh, pence) into separate uses: a pause longer than ``gap`` starts a new one."""
    out: list[dict] = []
    for t, kwh, pence in sorted(use):
        if out and t - out[-1]["end"] <= gap:
            s = out[-1]
            s["end"], s["kwh"], s["pence"] = t + step, s["kwh"] + kwh, s["pence"] + pence
        else:
            out.append({"start": t, "end": t + step, "kwh": kwh, "pence": pence})
    return [s for s in out if s["kwh"] >= min_kwh]


def _use_summary(uses: list[dict], now: datetime, tz: tzinfo) -> tuple[float, dict]:
    last = uses[-1]
    month = [u for u in uses if u["start"] > now - timedelta(days=30)]
    week = [u for u in uses if u["start"] > now - timedelta(days=7)]
    return round(last["pence"] / 100, 2), {
        "started": last["start"].astimezone(tz).isoformat(),
        "ended": last["end"].astimezone(tz).isoformat(),
        "kwh": _r(last["kwh"]),
        "pence_per_kwh": _r(last["pence"] / last["kwh"], 1),
        "uses_30d": len(month),
        "average_cost_30d_gbp": _r(mean(u["pence"] for u in month) / 100) if month else None,
        "kwh_30d": _r(sum(u["kwh"] for u in month), 1),
        "cost_30d_gbp": _r(sum(u["pence"] for u in month) / 100),
        "cost_7d_gbp": _r(sum(u["pence"] for u in week) / 100),
    }


def car_insights(elec: list[HalfHour], now: datetime, tz: tzinfo) -> Insights:
    use = [(r.at, r.ev_kwh, r.ev_pence) for r in elec if r.ev_kwh > 0.05]
    uses = sessions(use, HOUR / 2, 3 * HOUR, min_kwh=0.5)
    return {"last_car_charge": _use_summary(uses, now, tz)} if uses else {}


def price_by_hour(elec: list[HalfHour], rates: Rates) -> dict[datetime, float]:
    """Pence per kWh the house paid in each hour."""
    out: dict[datetime, list[float]] = defaultdict(list)
    for r in elec:
        out[r.at.replace(minute=0)].append(rates.pence(r.at) if r.pence is None or not r.kwh else r.pence / r.kwh)
    return {t: mean(v) for t, v in out.items()}


def appliance_insight(
    changes: dict[datetime, float], prices: dict[datetime, float], rates: Rates, now: datetime
) -> tuple[float, dict] | None:
    # A counter that resets, or catches up after an outage, isn't a use.
    use = [(t, k, k * prices.get(t, rates.pence(t))) for t, k in changes.items() if 0 < k < 3]
    uses = sessions(use, HOUR, 2 * HOUR, min_kwh=0.2)
    if not uses:
        return None
    state, attrs = _use_summary(uses, now, rates.tz)
    month = [u for u in uses if u["start"] > now - timedelta(days=30)]
    overnight = sum(u["kwh"] for u in month) * rates.fallback.offpeak_p
    attrs["saving_if_overnight_30d_gbp"] = _r(max(0.0, sum(u["pence"] for u in month) - overnight) / 100)
    return state, attrs


def appliance_key(name: str) -> str:
    return "last_use_" + "".join(c if c.isalnum() else "_" for c in name.lower())


# The bill


def bill_period(today: date, bill_day: int) -> tuple[date, date]:
    """First day of the current bill and of the next one."""
    start = today.replace(day=bill_day)
    if today.day < bill_day:
        start = (start.replace(day=1) - timedelta(days=1)).replace(day=bill_day)
    return start, (start.replace(day=28) + timedelta(days=4)).replace(day=bill_day)


def _day_cost(d: MeterDay, rates: Rates) -> float:
    return d.pence if d.pence is not None else sum(r.kwh * rates.pence(r.at) for r in d.rows)


def _bill_part(so_far: float, to_come: float, standing: float) -> dict:
    return {
        "used_so_far_gbp": _r(so_far / 100),
        "still_to_come_gbp": _r(to_come / 100),
        "standing_charge_gbp": _r(standing / 100),
        "total_gbp": _r((so_far + to_come + standing) / 100),
    }


def bill_insights(
    elec: list[MeterDay],
    gas: list[MeterDay],
    temps: DayTemps,
    forecast: dict[date, float],
    rates: Rates,
    today: date,
    bill_day: int,
    gas_price: float | None = None,
    weather: dict[date, Hour] | None = None,
) -> Insights:
    """What this bill will come to, from what is settled and what the weather will do."""
    if len(elec) < 7:
        return {}
    start, end = bill_period(today, bill_day)
    period = [start + timedelta(days=i) for i in range((end - start).days)]

    e_days = {d.day: d for d in elec}
    e_typical = mean(_day_cost(d, rates) for d in elec[-28:])
    e_standing = elec[-1].standing or rates.fallback.standing_p_per_day
    e_so_far = sum(_day_cost(e_days[d], rates) for d in period if d in e_days)
    e_to_come = e_typical * sum(1 for d in period if d not in e_days)
    parts = {"electricity": _bill_part(e_so_far, e_to_come, e_standing * len(period))}
    total = e_so_far + e_to_come + e_standing * len(period)

    price = gas_price or unit_price(gas)
    g_days = {d.day: d for d in gas}
    ahead = GasForecast(gas, temps, weather)
    if len(gas) >= 7 and price:
        recent = [t for d in sorted(temps)[-14:] for t in temps[d]]
        typical = mean(d.kwh for d in gas[-14:])

        # Measured weather for days not settled yet, then the forecast, then weather like the last fortnight's.
        outside = dict.fromkeys(period, recent) | {d: [t] for d, t in forecast.items()} | temps

        def expected(d: date) -> float:
            return ahead.expect(d, outside, weather) if ahead.simple else typical

        g_so_far = sum(
            g_days[d].kwh * price if g_days[d].pence is None else g_days[d].pence for d in period if d in g_days
        )
        g_to_come = sum(expected(d) * price for d in period if d not in g_days)
        parts["gas"] = _bill_part(g_so_far, g_to_come, gas[-1].standing * len(period))
        total += g_so_far + g_to_come + gas[-1].standing * len(period)

    attrs = {
        "from": start.isoformat(),
        "to": period[-1].isoformat(),
        "days_settled": sum(1 for d in period if d in e_days),
        "days_in_period": len(period),
        "weather_adjusted": "gas" in parts and ahead.simple is not None,
        **parts,
    }
    before_start, _ = bill_period(start - timedelta(days=1), bill_day)
    before = [before_start + timedelta(days=i) for i in range((start - before_start).days)]
    if all(d in e_days for d in before) and ("gas" not in parts or all(d in g_days for d in before)):
        last = sum(_day_cost(e_days[d], rates) + (e_days[d].standing or e_standing) for d in before)
        if "gas" in parts:
            last += sum(
                (g_days[d].kwh * price if g_days[d].pence is None else g_days[d].pence) + g_days[d].standing
                for d in before
            )
        attrs["previous_bill_gbp"] = _r(last / 100)
    return {"projected_bill": (round(total / 100, 2), attrs)}


# Carbon


def carbon_insights(
    elec: list[MeterDay], gas: list[MeterDay], intensity: dict[datetime, float], tz: tzinfo
) -> Insights:
    """Carbon over the last 30 settled days, and the cleanest hours to use electricity."""
    if not intensity:
        return {}
    newest = max(intensity)
    recent = [(t, v) for t, v in intensity.items() if t > newest - timedelta(days=30)]
    usual = mean(v for _, v in recent)
    by_hour: dict[int, list[float]] = defaultdict(list)
    for t, v in recent:
        by_hour[t.astimezone(tz).hour].append(v)
    profile = {h: mean(v) for h, v in by_hour.items()}
    ranked = sorted(profile, key=profile.get)
    out: Insights = {
        "cleanest_hour": (
            f"{ranked[0]:02}:00",
            {
                "cleanest_hours": [f"{h:02}:00" for h in sorted(ranked[:4])],
                "dirtiest_hours": [f"{h:02}:00" for h in sorted(ranked[-4:])],
                "average_g_per_kwh": round(usual),
                "g_per_kwh_by_hour": [round(profile[h]) if h in profile else None for h in range(24)],
            },
        )
    }
    e_days, g_days = {d.day: d for d in elec}, {d.day: d for d in gas}
    days = sorted(set(e_days) & set(g_days) if gas else e_days)[-30:]
    if days:
        grid = car = 0.0
        for d in days:
            for r in e_days[d].rows:
                g = intensity.get(r.at.replace(minute=0), usual) / 1000
                grid += r.kwh * g
                car += r.ev_kwh * g
        burnt = sum(g_days[d].kwh for d in days) * GAS_G_PER_KWH / 1000 if gas else 0.0
        out["carbon_footprint"] = (
            round((grid + burnt) / len(days), 1),
            {
                "days": len(days),
                "total_kg": round(grid + burnt),
                "electricity_kg": round(grid),
                "of_which_car_kg": round(car),
                "gas_kg": round(burnt),
            },
        )
    return out


class HouseInsights:
    """Keeps the settled data up to date and works out the insights from it."""

    def __init__(
        self,
        s: Settings,
        meter: MeterStore,
        stats: HAStats,
        rates: Rates,
        lat: float | None = None,
        lon: float | None = None,
        ha: HomeAssistant | None = None,
        timeline: Timeline | None = None,
        devices: DeviceStore | None = None,
    ):
        self.s, self.meter, self.stats, self.rates = s, meter, stats, rates
        self.lat, self.lon, self.ha, self.timeline, self.devices = lat, lon, ha, timeline, devices
        self.forecast: dict[date, float] = {}  # mean temperature of the days ahead, from Home Assistant
        self.fixed_gas_p: float | None = None  # pence per kWh, on a fixed gas tariff
        self.log = ApplianceLog(s.state_dir / "appliances.json")
        self.weather: OpenMeteo | None = None
        if s.house.weather_service and lat is not None and lon is not None:
            self.weather = OpenMeteo(lat, lon, s.state_dir / "weather.json")
        self.cars = CarLog(s.state_dir / "cars.json", s.house.car_sessions) if s.house.car_sessions else None
        charger = next((k for k in s.known_loads if k.category == "ev"), None)
        self._charger = charger.entity_id if charger else None
        self._charger_scale = 1.0 if charger and charger.unit.lower() == "kw" else 0.001

    def charger_known(self, t: datetime) -> bool:
        return t.replace(minute=0) in self.stats.means.get(self._charger or "", {})

    def charger_kwh(self, t: datetime) -> float:
        """What the charger's own sensor says went into the car in the hour holding ``t``."""
        return self.stats.means.get(self._charger or "", {}).get(t.replace(minute=0), 0.0) * self._charger_scale

    def outdoor(self) -> dict[datetime, float]:
        """Hourly temperatures outside: the house's own sensor, with gaps and earlier days from the weather service."""
        own = self.stats.means.get(self.s.house.outdoor_temperature or "", {})
        return (self.weather.temperatures(self.weather.past) | own) if self.weather else own

    def temps(self, now: datetime) -> DayTemps:
        temps = day_temperatures(self.outdoor(), self.rates.tz)
        temps.pop(now.astimezone(self.rates.tz).date(), None)  # the day isn't over
        return temps

    def split_days(self) -> tuple[dict[date, float], dict[date, float]]:
        """Daily kWh for the house and for the car. Before Octopus reported the car separately, the charger's
        own sensor says what it took; days with neither are left out."""
        home, car = {}, {}
        for d in self.meter.complete_days("electricity"):
            if d.pence is not None:
                car[d.day] = d.ev_kwh
            elif sum(1 for r in d.rows if self.charger_known(r.at)) >= 0.9 * len(d.rows):
                car[d.day] = min(d.kwh, sum(self.charger_kwh(r.at) / 2 for r in d.rows))
            else:
                continue
            home[d.day] = d.kwh - car[d.day]
        return home, car

    def refresh(self, octo: Octopus, now: datetime) -> None:
        """Fetch what is new. One source failing doesn't stop the others."""
        h = self.s.house
        try:
            self.meter.update(octo, now)
        except Exception as e:  # noqa: BLE001 - carry on with what we have
            log.warning("Could not fetch settled readings: %s", e)
        self.rates.billed = self.meter.billed_rates(now - timedelta(days=7))
        extra = [x for a in h.appliances.values() for x in (a.energy, a.water)]
        ids = [x for x in (h.outdoor_temperature, h.carbon_intensity, *h.rooms.values(), *extra, self._charger) if x]
        try:
            self.stats.refresh(ids, now)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not fetch Home Assistant statistics: %s", e)
        try:
            self.refresh_gas_price()
        except Exception as e:  # noqa: BLE001 - the price it has will do for now
            log.warning("Could not read the gas price from Home Assistant: %s", type(e).__name__)
        try:
            if h.forecast:
                self.forecast = self.stats.forecast(h.forecast, self.rates.tz)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not fetch the weather forecast: %s", type(e).__name__)
        if self.weather is not None:
            try:
                self.weather.refresh(now, self.stats.means.get(h.outdoor_temperature or "", {}))
            except Exception as e:  # noqa: BLE001 - the message would hold the address, with the position in it
                log.warning("Could not reach the weather service: %s", type(e).__name__)
        try:
            self._refresh_runs(now)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not read appliance runs: %s", type(e).__name__)

        if self.cars is not None:
            try:
                self.cars.refresh()
            except Exception as e:  # noqa: BLE001 - the sessions already saved still count
                log.warning("Could not read which car was charging: %s", type(e).__name__)

        try:
            self._refresh_devices(now)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not look for devices that measure power: %s", type(e).__name__)

    def refresh_gas_price(self) -> None:
        if self.ha is not None:
            self.fixed_gas_p = fixed_gas_price(self.ha.states(), self.fixed_gas_p)

    def _refresh_devices(self, now: datetime) -> None:
        if self.devices is None or self.ha is None:
            return
        registries, states = self.stats.registries(), self.ha.states()
        found = find(*registries, states)
        lights = switchables(*registries, states)
        signals = signal_choices(*registries, states)
        if found:
            self.stats.refresh([d["entity"] for d in found], now, DEVICE_HISTORY)
        prices = price_by_hour(list(self.meter.rows["electricity"].values())[-DEVICE_HISTORY.days * 48 :], self.rates)
        means = self.stats.means
        trend = over_time(found, means, prices, self.rates, now, self.rates.tz)
        used = usage(found, means, prices, self.rates, now)
        self.devices.set_found(found, used, trend, lights, signals, typical(found, means))

    def _refresh_runs(self, now: datetime) -> None:
        watched = {n: a for n, a in self.s.house.appliances.items() if a.state}
        if not watched or self.ha is None:
            return
        for name, a in watched.items():
            ids = [x for x in (a.state, a.energy, a.water) if x]
            self.log.update(name, a, self.ha.raw_history(ids, now - LOOK_BACK, now), self.rates, self.timeline)
        self.log.save()

    def _ahead(self, today: date) -> dict[date, float]:
        """Mean temperature of each coming day: forecast, then normal for the time of year."""
        if self.weather is None:
            return self.forecast
        days = [today + timedelta(days=i) for i in range(32)]
        normal = {d: mean(v) for d in days if (v := self.weather.normal(d))}
        ahead = day_temperatures(self.weather.temperatures(self.weather.ahead), self.rates.tz)
        return normal | self.forecast | {d: mean(v) for d, v in ahead.items()}

    def insights(self, ledger_days: list[Day], now: datetime) -> Insights:
        h, tz = self.s.house, self.rates.tz
        elec, gas = self.meter.complete_days("electricity"), self.meter.complete_days("gas")
        elec_rows = list(self.meter.rows["electricity"].values())
        outdoor, temps = self.outdoor(), self.temps(now)
        today = now.astimezone(tz).date()
        is_dark = (lambda t: sun.is_dark(t, self.lat, self.lon)) if self.lat is not None else None

        out = gas_insights(gas, temps, h.boiler_efficiency, self.fixed_gas_p)
        rooms = {name: self.stats.means.get(eid, {}) for name, eid in h.rooms.items()}
        out |= room_insights(rooms, outdoor, hourly(list(self.meter.rows["gas"].values())), now, is_dark)
        out |= base_load_insights(elec, unit_price(elec, 30))
        out |= full_price_insights(elec, ledger_days, self.rates)
        out |= car_insights(elec_rows, now, tz)
        prices = price_by_hour(elec_rows, self.rates)
        for name, a in h.appliances.items():
            if seen := summary(self.log.runs.get(name, {}), now):
                out[appliance_key(name)] = (seen.pop("cost_gbp"), seen)
            elif found := appliance_insight(self.stats.changes.get(a.energy, {}), prices, self.rates, now):
                out[appliance_key(name)] = found
        weather = daily_weather(self.weather.past | self.weather.ahead, tz) if self.weather is not None else None
        out |= bill_insights(
            elec, gas, temps, self._ahead(today), self.rates, today, h.bill_day, self.fixed_gas_p, weather
        )
        out |= carbon_insights(elec, gas, self.stats.means.get(h.carbon_intensity or "", {}), tz)
        return out
