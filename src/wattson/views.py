"""What the dashboard shows: months of daily figures, and findings put into words.

Everything is built here, on the polling thread, into plain data. The web server only hands out the result.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta, tzinfo
from statistics import mean, median

from . import gaps
from .appliances import monthly
from .cars import charges, match
from .house import (
    GAS_G_PER_KWH,
    HouseInsights,
    Insights,
    appliance_key,
    day_temperatures,
    expected_gas,
    gas_model,
    hourly,
    unit_price,
)
from .ledger import Day
from .meter import MeterDay
from .tariff import Rates
from .tariffwatch import TariffWatch, billed_prices
from .timeline import Timeline

HOUR = timedelta(hours=1)
BATTERY_SIZES = [2.5 * i for i in range(1, 9)]  # kWh
BATTERY_KWH_PER_HALF_HOUR = 1.8  # a 3.6 kW inverter
BATTERY_EFFICIENCY = 0.9
BLOCKS = [
    "midnight to 04:00",
    "04:00 to 08:00",
    "08:00 to 12:00",
    "12:00 to 16:00",
    "16:00 to 20:00",
    "20:00 to midnight",
]


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(x, nd)


def _half_hours(d: MeterDay, tz: tzinfo, value) -> list[float | None]:
    """48 values by the clock. The hour repeated in October is averaged; the one skipped in March is None."""
    slots: list[list[float]] = [[] for _ in range(48)]
    for r in d.rows:
        t = r.at.astimezone(tz)
        v = value(r)
        if v is not None:
            slots[t.hour * 2 + t.minute // 30].append(v)
    return [_r(mean(s), 3) if s else None for s in slots]


def has_split(d: MeterDay) -> bool:
    """Whether Octopus gave costs for the day, and with them the car's share."""
    return d.pence is not None


def _by_car(d: MeterDay, matched: dict) -> dict[str, list[float]]:
    """Each car's share of the day: [kWh, pounds]."""
    out: dict[str, list[float]] = {}
    for r in d.rows:
        if (s := matched.get(r.at)) is not None:
            x = out.setdefault(s.car, [0.0, 0.0])
            x[0] += r.ev_kwh
            x[1] += r.ev_pence / 100
    return {car: [_r(kwh, 3), _r(gbp, 4)] for car, (kwh, gbp) in out.items()}


def day_records(h: HouseInsights, now: datetime, matched: dict | None = None) -> list[dict]:
    """One record per settled day: use, cost, weather, rooms and carbon. ``matched`` says whose each half hour
    of car charging was."""
    tz, house = h.rates.tz, h.s.house
    elec = {d.day: d for d in h.meter.complete_days("electricity")}
    gas = {d.day: d for d in h.meter.complete_days("gas")}
    temps = h.temps(now)
    model = gas_model(list(gas.values()), temps)
    _, car = h.split_days()
    rooms = {n: day_temperatures(h.stats.means.get(e, {}), tz) for n, e in house.rooms.items()}
    intensity = h.stats.means.get(house.carbon_intensity or "", {})
    cut = (h.rates.fallback.peak_p + h.rates.fallback.offpeak_p) / 2
    out = []
    for day in sorted(set(elec) | set(gas)):
        rec: dict = {"d": day.isoformat()}
        if e := elec.get(day):
            rec["e"] = {
                "kwh": _r(e.kwh),
                "hh": _half_hours(e, tz, lambda r: r.kwh - r.ev_kwh),
                "low_w": round(mean(sorted(r.kwh for r in e.rows)[:3]) * 2000),
            }
            if not has_split(e) and day in car:
                # Before Octopus reported the car, the charger's own sensor says what it took.
                rec["e"]["ev_est"] = _r(car[day])
                rec["e"]["hh"] = _half_hours(e, tz, lambda r: max(0.0, r.kwh - h.charger_kwh(r.at) / 2))
                rec["e"]["ev_hh"] = _half_hours(e, tz, lambda r: min(r.kwh, h.charger_kwh(r.at) / 2))
            if has_split(e):
                full = [r for r in e.rows if r.kwh - r.ev_kwh > 0 and (r.pence - r.ev_pence) / (r.kwh - r.ev_kwh) > cut]
                rec["e"] |= {
                    "gbp": _r(e.pence / 100),
                    "standing": _r(e.standing / 100),
                    "ev": _r(e.ev_kwh),
                    "ev_gbp": _r(sum(r.ev_pence for r in e.rows) / 100),
                    "full_kwh": _r(sum(r.kwh - r.ev_kwh for r in full)),
                    "full_gbp": _r(sum(r.pence - r.ev_pence for r in full) / 100),
                    "ev_hh": _half_hours(e, tz, lambda r: r.ev_kwh),
                    "p": _half_hours(e, tz, lambda r: r.pence / r.kwh if r.kwh > 0.01 else None),
                }
                if cars := _by_car(e, matched or {}):
                    rec["e"]["cars"] = cars
            known = [(r, intensity[t]) for r in e.rows if (t := r.at.replace(minute=0)) in intensity]
            if len(known) >= 0.8 * len(e.rows):
                usual = mean(g for _, g in known)
                rec["co2"] = {
                    "e": _r(sum(r.kwh * intensity.get(r.at.replace(minute=0), usual) for r in e.rows) / 1000),
                    "ev": _r(sum(r.ev_kwh * intensity.get(r.at.replace(minute=0), usual) for r in e.rows) / 1000),
                    "g_per_kwh": round(usual),
                }
        if g := gas.get(day):
            rec["g"] = {"kwh": _r(g.kwh), "hh": _half_hours(g, tz, lambda r: r.kwh)}
            if g.pence is not None:
                rec["g"] |= {"gbp": _r(g.pence / 100), "standing": _r(g.standing / 100)}
            if model and day in temps:
                rec["g"]["expected"] = _r(expected_gas(model, temps[day]))
            rec.setdefault("co2", {})["g"] = _r(g.kwh * GAS_G_PER_KWH / 1000)
        if t := temps.get(day):
            rec["t"] = [_r(mean(t), 1), _r(min(t), 1), _r(max(t), 1)]
        if r := {n: _r(mean(v[day]), 1) for n, v in rooms.items() if day in v}:
            rec["rooms"] = r
        out.append(rec)
    return out


def recent_hours(h: HouseInsights, now: datetime, days: int = 14) -> dict:
    """Hour by hour: each room, outside, and the gas burnt."""
    house = h.s.house
    start = (now - timedelta(days=days)).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    hours = [start + i * HOUR for i in range(days * 24)]
    gas = hourly(list(h.meter.rows["gas"].values()))
    outdoor = h.outdoor()
    return {
        "start": int(start.timestamp()),
        "outdoor": [_r(outdoor.get(t), 1) for t in hours],
        "rooms": {n: [_r(h.stats.means.get(e, {}).get(t), 1) for t in hours] for n, e in house.rooms.items()},
        "gas": [_r(gas.get(t)) for t in hours],
    }


def battery_savings(elec: list[MeterDay], rates: Rates) -> list[dict]:
    """What a home battery filled at the cheap rate would have saved, per year, for each size."""
    rows = [r for d in elec if has_split(d) for r in d.rows]
    days = sum(1 for d in elec if has_split(d))
    if days < 28:
        return []
    low = rates.fallback.offpeak_p
    cut = (rates.fallback.peak_p + low) / 2
    out = []
    for size in BATTERY_SIZES:
        stored = saved = used = 0.0
        for r in rows:
            home = r.kwh - r.ev_kwh
            price = (r.pence - r.ev_pence) / home if home > 0.01 else rates.pence(r.at)
            if price <= cut:
                charge = min(BATTERY_KWH_PER_HALF_HOUR, size - stored)
                stored += charge
                saved -= charge / BATTERY_EFFICIENCY * low
            else:
                give = min(BATTERY_KWH_PER_HALF_HOUR, stored, max(0.0, home))
                stored -= give
                used += give
                saved += give * rates.fallback.peak_p  # what it costs now, not what it cost then
        out.append(
            {"kwh": size, "gbp_per_year": round(saved / 100 * 365 / days), "used_per_day_kwh": _r(used / days, 1)}
        )
    return out


def car_days(elec: list[MeterDay], n: int = 30) -> dict | None:
    """What the car took and cost over the last ``n`` settled days, as the Car tab adds it up."""
    days = [d for d in elec if has_split(d)][-n:]
    if not days:
        return None
    return {
        "kwh": _r(sum(d.ev_kwh for d in days)),
        "gbp": _r(sum(sum(r.ev_pence for r in d.rows) for d in days) / 100),
        "days": len(days),
    }


def unusual_days(elec: list[MeterDay], gas: list[MeterDay], temps: dict, tz: tzinfo, limit: int = 12) -> list[dict]:
    """Days that stand out from the weeks before them, and what stood out."""
    out = []
    split = [d for d in elec if has_split(d)]
    home = [d.kwh - d.ev_kwh for d in split]
    blocks = [_blocks(d, tz) for d in split]
    for i in range(max(21, len(split) - 90), len(split)):
        before = home[i - 28 if i >= 28 else 0 : i]
        usual = median(before)
        spread = 1.4826 * median(abs(x - usual) for x in before)
        diff = home[i] - usual
        if abs(diff) > max(3.0, 2.5 * spread):
            typical = [median(b[k] for b in blocks[max(0, i - 28) : i]) for k in range(6)]
            gaps = [blocks[i][k] - typical[k] for k in range(6)]
            k = max(range(6), key=lambda k: gaps[k] * (1 if diff > 0 else -1))
            out.append(
                {
                    "d": split[i].day.isoformat(),
                    "fuel": "electricity",
                    "kwh": _r(home[i], 1),
                    "usual": _r(usual, 1),
                    "why": f"Mostly {BLOCKS[k]}.",
                }
            )
    model = gas_model(gas, temps)
    if model:
        for d in [d for d in gas[-90:] if d.day in temps]:
            expected = expected_gas(model, temps[d.day])
            if abs(d.kwh - expected) > 2 * model["sigma"]:
                out.append(
                    {
                        "d": d.day.isoformat(),
                        "fuel": "gas",
                        "kwh": _r(d.kwh, 1),
                        "usual": _r(expected, 1),
                        "why": f"{'Less' if d.kwh < expected else 'More'} than a day averaging "
                        f"{_deg(mean(temps[d.day]))} °C outside usually takes.",
                    }
                )
    return sorted(out, key=lambda x: x["d"], reverse=True)[:limit]


def _deg(v: float) -> str:
    """A temperature to the nearest degree, never "-0"."""
    return str(round(v))


def _blocks(d: MeterDay, tz: tzinfo) -> list[float]:
    """House use in six four-hour blocks."""
    out = [0.0] * 6
    for r in d.rows:
        out[r.at.astimezone(tz).hour // 4] += r.kwh - r.ev_kwh
    return out


def year_on_year(days: list[MeterDay], n: int = 30) -> dict | None:
    """The last ``n`` settled days against the same dates a year earlier."""
    by_day = {d.day: d.kwh for d in days}
    now_kwh = then_kwh = 0.0
    pairs = 0
    for d in days[-n:]:
        # 52 weeks back, so weekdays line up.
        then = by_day.get(d.day - timedelta(weeks=52))
        if then is not None:
            now_kwh, then_kwh, pairs = now_kwh + d.kwh, then_kwh + then, pairs + 1
    if pairs < 0.8 * n or not then_kwh:
        return None
    return {
        "days": pairs,
        "kwh": _r(now_kwh, 0),
        "year_ago_kwh": _r(then_kwh, 0),
        "change": _r(100 * (now_kwh / then_kwh - 1), 0),
    }


def full_price_year(elec: list[MeterDay], rates: Rates) -> dict | None:
    """A year of electricity at today's prices, from every day with costs: how much at the full rate, and in all."""
    days = [d for d in elec if has_split(d)]
    if len(days) < 28:
        return None
    full_p, cheap_p = rates.fallback.peak_p, rates.fallback.offpeak_p
    cut = (full_p + cheap_p) / 2
    full = home = car = car_p = 0.0
    for r in (r for d in days for r in d.rows):
        k, p = r.kwh - r.ev_kwh, r.pence - r.ev_pence
        home, car, car_p = home + k, car + r.ev_kwh, car_p + r.ev_pence
        if k > 0 and p / k > cut:
            full += k
    scale = 365 / len(days)
    house_p = full * full_p + (home - full) * cheap_p
    return {
        "days": len(days),
        "kwh": round(full * scale),
        "gbp": round(full * full_p * scale / 100),
        "tenth_gbp": round(0.1 * scale * full * (full_p - cheap_p) / 100),
        "house_kwh": round(home * scale),
        "house_gbp": round(house_p * scale / 100),
        "all_kwh": round((home + car) * scale),
        "all_gbp": round((house_p + car_p) * scale / 100),
    }


def week_shape(elec: list[MeterDay]) -> dict | None:
    """House use on weekdays and at weekends over the last eight weeks."""
    recent = [d for d in elec if has_split(d)][-56:]
    work = [d.kwh - d.ev_kwh for d in recent if d.day.weekday() < 5]
    rest = [d.kwh - d.ev_kwh for d in recent if d.day.weekday() >= 5]
    return {"weekday": _r(mean(work), 1), "weekend": _r(mean(rest), 1)} if len(work) >= 10 and len(rest) >= 4 else None


def categories(days: list[Day], standing: bool = False) -> dict:
    """Where the electricity went, per category, over the last 30 recorded days."""
    recent = [d for d in days if d.samples >= 0.9 * 8640][-30:]
    kwh: dict[str, float] = defaultdict(float)
    gbp: dict[str, float] = defaultdict(float)
    for d in recent:
        for c, k in d.kwh.items():
            kwh[c] += k
            gbp[c] += d.pence.get(c, 0.0) / 100
    return {
        "days": len(recent),
        "kwh": {c: _r(v) for c, v in kwh.items()},
        "gbp": {c: _r(v) for c, v in gbp.items()},
        "boils": sum(len(d.kettle_starts) for d in recent),
        "daily": [{"d": d.day, "kwh": {c: _r(v) for c, v in d.kwh.items()}} for d in recent],
    }


def category_trend(days: list[Day], timeline: Timeline | None, filled: dict | None = None) -> dict[str, list[dict]]:
    """kWh and pounds per category for every fully recorded day, and for every hour of the last week.
    Days in ``filled`` come from settled half hours instead."""
    recorded = [x for day in timeline.days()[-8:] for x in _hours(timeline.read(day))] if timeline else []
    hours = recorded + gaps.trend_hours(filled or {}, {x["d"] for x in recorded})
    whole = [
        {
            "d": d.day,
            "kwh": {c: _r(v, 3) for c, v in d.kwh.items()},
            "gbp": {c: _r(d.pence.get(c, 0.0) / 100, 3) for c in d.kwh},
        }
        for d in days
        if d.samples >= 0.9 * 8640
    ]
    return {
        "days": sorted(whole + gaps.trend_days(filled or {}), key=lambda x: x["d"]),
        "hours": sorted(hours, key=lambda x: x["d"])[-168:],
    }


UNEXPLAINED = ("always_on", "background", "unidentified")


def unexplained_by_hour(timeline: Timeline | None, days: int = 30) -> dict:
    """What nothing explains yet, as average watts in each hour of the day, weekdays and weekends apart, over the
    last ``days`` days on record. Hours with no readings are left out of the average."""
    if timeline is None:
        return {}
    sums: dict[str, list[list[float]]] = {}
    counted = {"weekdays": 0, "weekends": 0}
    for day in timeline.days()[-days:]:
        raw = timeline.read(day)
        if not raw:
            continue
        rec = json.loads(raw)
        if sum(1 for n in rec["n"] if n) < 0.9 * len(rec["n"]):
            continue  # a part day would skew the hours it has
        kind = "weekends" if date.fromisoformat(day).weekday() >= 5 else "weekdays"
        counted[kind] += 1
        per = len(rec["n"]) // 24
        for c in UNEXPLAINED:
            w = rec["w"].get(c)
            if w is None:
                continue
            acc = sums.setdefault(f"{kind}|{c}", [[0.0, 0] for _ in range(24)])
            for i, n in enumerate(rec["n"]):
                if n:
                    acc[i // per][0] += w[i]
                    acc[i // per][1] += 1
    out: dict = {"days": counted}
    for key, acc in sums.items():
        kind, c = key.split("|")
        out.setdefault(kind, {})[c] = [_r(t / n, 0) if n else None for t, n in acc]
    return out


def _hours(raw: bytes | None) -> list[dict]:
    """A day's five-minute steps as hours. An hour with much missing is left out."""
    if not raw:
        return []
    rec, out = json.loads(raw), []
    per = len(rec["n"]) // 24
    for h in range(24):
        steps = [i for i in range(h * per, (h + 1) * per) if rec["n"][i]]
        prices = [p for p in rec["price"][h * 2 : h * 2 + 2] if p is not None]
        if len(steps) < 0.75 * per or not prices:
            continue
        kwh, gbp = {}, {}
        for c, w in rec["w"].items():
            # Each step stands for its share of the hour, so a missing one doesn't look like a dip.
            kwh[c] = _r(sum(w[i] for i in steps) / len(steps) / 1000, 4)
            paid = sum(w[i] * _price(rec["price"], i * 48 // len(rec["n"]), prices) for i in steps)
            gbp[c] = _r(paid / len(steps) / 100_000, 4)
        out.append({"d": f"{rec['day']}T{h:02}", "kwh": kwh, "gbp": gbp})
    return out


def _price(prices: list[float | None], slot: int, spare: list[float]) -> float:
    return spare[0] if prices[slot] is None else prices[slot]


def lights(days: list[Day], known: dict[str, dict], full_p: float) -> list[dict]:
    """Each light's hours and estimated energy over the last 30 days, at the best wattage known now."""
    recent = [d for d in days if d.switches][-30:]
    out = []
    # Lights, and things that say when they're on. A switched socket on a strip isn't a light: it is counted in the
    # plug that feeds it, and its on or off says nothing about what is plugged into it.
    shown = {e for e, x in known.items() if e.startswith("light.") or x.get("signal")}
    for eid in sorted({e for d in recent for e in d.switches} & shown):
        on = [d.switches.get(eid, {}).get("on_minutes", 0.0) for d in recent]
        hours = sum(on) / 60
        if hours < 0.05:
            continue
        info = known[eid]
        kwh = hours * info["watts"] / 1000
        per_day = 1 / len(recent)
        out.append(
            {
                "entity": eid,
                "name": info["name"],
                "room": info.get("room"),
                "plug": info.get("plug"),
                "counted_in": info.get("counted_in"),
                **({"signal": True} if info.get("signal") else {}),
                **{k: info[k] for k in ("n", "pm", "meter_watts") if k in info},
                "watts": info["watts"],
                "source": info["source"],
                "days": len(recent),
                "hours_per_day": _r(hours * per_day, 1),
                "switched_on": sum(d.switches.get(eid, {}).get("starts", 0) for d in recent),
                "kwh": _r(kwh),
                "gbp_per_year": _r(kwh * per_day * 365 * full_p / 100),
            }
        )
    return sorted(out, key=lambda x: -x["kwh"])


def appliances(h: HouseInsights) -> list[dict]:
    out = []
    for name, a in h.s.house.appliances.items():
        water = h.stats.changes.get(a.water or "", {})
        runs = [{"start": t, **r} for t, r in h.log.runs.get(name, {}).items()]
        out.append(
            {"name": name, "runs": runs[-60:], "months": monthly(h.stats.changes.get(a.energy, {}), water, h.rates.tz)}
        )
    return out


# Findings


def _versus_last_year(y: dict, fuel: str) -> str:
    if abs(y["change"]) < 3:
        return f"You used about the same {fuel} as this time last year"
    return f"You used {abs(y['change']):.0f}% {_more(y['change'])} {fuel} than this time last year"


def _gbp(x: float) -> str:
    return f"£{x:,.0f}" if abs(x) >= 10 else f"£{x:,.2f}"


def _more(x: float) -> str:
    return "more" if x > 0 else "less"


def findings(ins: Insights, extra: dict) -> list[dict]:
    """The insights in words, the ones worth most money first.
    Each has a tab it belongs to, a kind (save, watch, good or info) and, for savings, pounds a year."""
    out: list[dict] = []

    def add(tab: str, kind: str, title: str, text: str, gbp: float | None = None) -> None:
        out.append({"tab": tab, "kind": kind, "title": title, "text": text, "gbp_per_year": gbp})

    def get(key: str) -> tuple:
        return ins.get(key, (None, {}))

    v, a = get("projected_bill")
    if v is not None:
        before = a.get("previous_bill_gbp")
        parts = [f"{n} {_gbp(a[n]['total_gbp'])}" for n in ("electricity", "gas") if n in a]
        text = f"That is {' and '.join(parts)}, standing charges included."
        if before:
            text += f" The last bill came to {_gbp(before)}."
        if a["days_settled"] < 7:
            text += f" Only {a['days_settled']} of {a['days_in_period']} days are settled, so expect it to move."
        add("bill", "info", f"This bill is heading for {_gbp(v)}", text)

    v, a = get("full_price_cost")
    full = extra.get("full_price")
    if v and a.get("kwh") and full:
        add(
            "savings",
            "save",
            f"Moving a tenth of your full-price electricity overnight saves about {_gbp(full['tenth_gbp'])} a year",
            f"In the last {a['days']} days the house used {a['kwh']:.0f} kWh at the full rate, costing {_gbp(v)}. That "
            f"is {a['share_of_house_use']:.0f}% of what the house used, car left out. Each kWh moved overnight "
            f"saves {a['saving_per_kwh_moved_p']:.0f}p. The dearest hours start at {', '.join(a['busiest_hours'])}.",
            full["tenth_gbp"],
        )

    v, a = get("thermostat_saving")
    if v:
        add(
            "gas",
            "save",
            f"Turning the heating down 1 °C saves about {_gbp(v)} a year",
            f"It would cut roughly {a['kwh_per_year']:,} kWh of gas over about {a['heating_days_per_year']} heating "
            "days. This comes from how your own gas use follows the weather, not a national average.",
            v,
        )

    batteries = extra.get("battery") or []
    if batteries:
        b = next((x for x in batteries if x["kwh"] == 10), batteries[-1])
        add(
            "savings",
            "info",
            f"A {b['kwh']:g} kWh home battery would have saved about {_gbp(b['gbp_per_year'])} a year",
            f"Filled at the cheap rate, it would have covered {b['used_per_day_kwh']:.0f} kWh a day of full-price use. "
            "To see how long one takes to pay back, divide its price, fitted, by the yearly saving.",
        )

    v, a = get("gas_per_degree")
    if v:
        cost = f", about {_gbp(a['cost_per_degree_gbp'])}" if a.get("cost_per_degree_gbp") else ""
        add(
            "gas",
            "info",
            f"Each degree colder outside costs {v:.0f} kWh of gas a day{cost}",
            f"The heating starts to matter below about {a['heating_needed_below_c']:g} °C outside. Hot water and "
            f"cooking use about {a['hot_water_and_cooking_kwh_per_day']:.0f} kWh a day whatever the weather. "
            f"The weather explains {100 * a['r2']:.0f}% of the change in your gas use from day to day.",
        )

    v, a = get("gas_vs_weather")
    if v is not None and a.get("unusual"):
        add(
            "gas",
            "watch",
            f"Gas on {_day(a['day'])} was {abs(v):.0f}% {_more(v)} than the weather suggests",
            f"The house used {a['actual_kwh']:.0f} kWh against an expected {a['expected_kwh']:.0f} kWh. A mild day "
            "straight after a cold spell often does this, because the house is still warming up.",
        )

    v, a = get("base_load_change")
    if v is not None:
        rising = get("base_load_rising")[0] == "ON"
        cost = a.get("cost_per_year_gbp")
        tail = f" Over a year the difference is worth about {_gbp(abs(cost))}." if cost else ""
        if rising:
            add(
                "electricity",
                "watch",
                f"Something new seems to be on all the time: {v} W more than usual",
                f"The lowest the house drops to is now {a['base_load_w']} W, up from {a['usual_w']} W. Look for "
                f"something left on, or a fridge or freezer running constantly.{tail}",
            )
        elif v < -25:
            add(
                "electricity",
                "good",
                f"The always-on load has dropped by {-v} W",
                f"The lowest the house drops to is now {a['base_load_w']} W, down from {a['usual_w']} W over the "
                f"four weeks before.{tail}",
            )
        else:
            add(
                "electricity",
                "info",
                f"The always-on load is steady at about {a['base_load_w']} W",
                f"That is what the house never drops below. The four weeks before it was {a['usual_w']} W.",
            )

    v, a = get("last_car_charge")
    # The same settled days as the Car tab, so the two agree.
    car = extra.get("car_30d") or {"kwh": a.get("kwh_30d"), "gbp": a.get("cost_30d_gbp"), "days": 30}
    if v is not None and car["kwh"]:
        rate = 100 * car["gbp"] / car["kwh"]
        add(
            "car",
            "info",
            f"The car cost {_gbp(car['gbp'])} in {car['days']} days, at {rate:.1f}p per kWh",
            f"It took {car['kwh']:.0f} kWh over {a['uses_30d']} charges. The last one added {a['kwh']:.1f} kWh "
            f"for {_gbp(v)}.",
        )

    v, a = get("cooling_time")
    if v:
        rooms = {n: x for n, x in a["rooms"].items() if x}
        text = (
            f"That is with the heating off and {a['degrees_warmer_than_outside']:.0f} °C warmer inside than out. "
            "A longer time means the house holds its heat better."
        )
        if len(rooms) > 1:
            worst = min(rooms, key=rooms.get)
            text += f" The {worst} loses heat fastest, at {rooms[worst]:.1f} hours."
        add("gas", "info", f"The house takes about {v:.1f} hours to cool by 1 °C", text)

    ahead = extra.get("outlook") or {}
    v, a = get("forecast_7_days")
    if v is not None:
        add(
            "forecast",
            "info",
            f"The next seven days should cost about {_gbp(v)}",
            f"That is {a['gas_kwh']:.0f} kWh of gas and {a['electricity_kwh']:.0f} kWh of electricity. The coldest day "
            f"looks like {_day(a['coldest_day'])}, averaging {a['coldest_mean_c']:.0f} °C.",
        )
    if y := ahead.get("year"):
        add(
            "forecast",
            "info",
            f"The next 12 months should cost about {_gbp(y['gbp'])} at today's prices",
            f"The weather alone could make that {_gbp(y['lo'])} in a mild year or {_gbp(y['hi'])} in a cold one, "
            f"going by the last {y['years']} years. Changes in how you live matter more than that.",
        )
    effect = ahead.get("drivers") or {}
    if w := effect.get("wind"):
        add(
            "gas",
            "watch" if w["percent"] >= 10 else "info",
            f"Every extra 5 mph of wind takes about {w['per_5mph_percent']}% more gas",
            f"That is {w['per_5mph_kwh']:.0f} kWh on an average heating day, at the same temperature. The usual is "
            f"{w['usual_mph']} mph, and one day in ten averages over {w['windy_mph']} mph. Wind gets heat out through "
            "gaps, so draught-proofing doors, windows and the loft hatch is the cheap thing to try.",
        )
    if w := effect.get("sun"):
        add(
            "gas",
            "good",
            f"A bright day saves about {w['kwh']:.0f} kWh of gas against a dull one",
            "Sunshine through the windows does some of the heating. Opening curtains on the sunny side by day, and "
            "closing them at dusk, makes the most of it.",
        )
    if c := ahead.get("adjusted"):
        less = c["change"] < 0
        add(
            "gas",
            "good" if c["change"] <= -5 else "watch" if c["change"] >= 10 else "info",
            f"Allowing for the weather, you use {abs(c['change'])}% {'less' if less else 'more'} gas than last winter"
            if abs(c["change"]) >= 3
            else "Allowing for the weather, your gas use is the same as last winter",
            f"The last {c['days']} days used {c['kwh']:,} kWh. In the same weather, last winter's habits would have "
            f"used {c['would_have_kwh']:,} kWh.",
        )
    panels = ahead.get("solar") or []
    if panels:
        x = next((x for x in panels if x["kwp"] == 4), panels[-1])
        add(
            "savings",
            "info",
            f"A {x['kwp']} kWp solar roof would have saved about {_gbp(x['saved_gbp'])} last year, before selling any",
            f"It would have made about {x['made_kwh']:,} kWh and the house would have used {x['used_kwh']:,} of them. "
            "Selling the rest adds more: on the Savings tab you can set the price you'd get.",
        )
    lit = extra.get("lights") or []
    if lit and lit[0]["days"] >= 3:
        year = sum(x["gbp_per_year"] for x in lit)
        guess = sum(1 for x in lit if x["source"] == "assumed")
        text = f"{lit[0]['name']} uses the most, on for {lit[0]['hours_per_day']:g} hours a day."
        if guess:
            text += f" {guess} of the {len(lit)} lights still have an assumed wattage, so this is a rough figure."
        add("appliances", "info", f"Your smart lights cost about {_gbp(year)} a year", text)
    for d in extra.get("devices") or []:
        used = d.get("used") or {}
        idle = used.get("idle_w") or 0
        cost = round(idle / 1000 * 8766 * (extra.get("average_p") or 30) / 100)
        if cost >= 25 and used.get("days", 0) >= 3:
            add(
                "devices",
                "save",
                f"{d['called'] or d['label']} costs about {_gbp(cost)} a year before it does anything",
                f"It draws {idle} W even in its quietest hours. If it doesn't need to be on all the time, that is the "
                "most you could save by switching it off.",
                cost,
            )
    for x in extra.get("appliances") or []:
        v, a = get(appliance_key(x["name"]))
        if a.get("runs_30d"):
            text = f"It reported {a['kwh_30d']:g} kWh"
            text += f" and {a['litres_30d']:,} litres of water." if a.get("litres_30d") else "."
            add("appliances", "info", f"{x['name']}: {a['runs_30d']} runs in the last 30 days", text)

    if y := extra.get("year_on_year", {}).get("gas") if not ahead.get("adjusted") else None:
        add(
            "gas",
            "good" if y["change"] <= -3 else "info",
            _versus_last_year(y, "gas"),
            f"The last {y['days']} settled days came to {y['kwh']:,.0f} kWh against {y['year_ago_kwh']:,.0f} kWh. "
            "Neither figure is adjusted for the weather, so a colder spell can explain a rise.",
        )
    if y := extra.get("year_on_year", {}).get("electricity"):
        add(
            "electricity",
            "good" if y["change"] <= -3 else "info",
            _versus_last_year(y, "electricity"),
            f"The last {y['days']} settled days came to {y['kwh']:,.0f} kWh against {y['year_ago_kwh']:,.0f} kWh. "
            "This includes the car, which can swing it a lot.",
        )

    if w := extra.get("week"):
        diff = w["weekend"] - w["weekday"]
        if abs(diff) > 0.08 * w["weekday"]:
            add(
                "electricity",
                "info",
                f"Weekends use {abs(diff):.1f} kWh a day {_more(diff)} than weekdays",
                f"The house averages {w['weekend']:.1f} kWh on a weekend day and {w['weekday']:.1f} kWh on a weekday, "
                "car left out, over the last eight weeks.",
            )

    c = extra.get("categories") or {}
    if c.get("boils") and c["gbp"].get("kettle"):
        year = c["gbp"]["kettle"] * 365 / c["days"]
        add(
            "electricity",
            "info",
            f"A kettle boil costs about {100 * c['gbp']['kettle'] / c['boils']:.0f}p",
            f"It boiled {c['boils']} times in {c['days']} days, which is about {_gbp(year)} a year. Boiling only "
            "what you need is the whole saving here.",
        )

    v, a = get("cleanest_hour")
    if v:
        g = a["g_per_kwh_by_hour"]
        known = [x for x in g if x is not None]
        add(
            "carbon",
            "info",
            f"Electricity is cleanest around {v}",
            f"Over the last 30 days it averaged {min(known)} g of CO₂ per kWh then, against {max(known)} g at the "
            "worst hour. Your cheap overnight hours are also among the cleanest.",
        )
    v, a = get("carbon_footprint")
    if v:
        biggest = "Gas" if a["gas_kg"] > a["electricity_kg"] else "Electricity"
        share = 100 * max(a["gas_kg"], a["electricity_kg"]) / max(1, a["total_kg"])
        add(
            "carbon",
            "info",
            f"The house and car emit about {v:.0f} kg of CO₂ a day",
            f"{biggest} is {share:.0f}% of it. The car is {a['of_which_car_kg']} kg of the {a['total_kg']} kg "
            f"over {a['days']} days.",
        )
    order = {"watch": 0, "save": 1, "good": 2, "info": 3}
    return sorted(out, key=lambda f: (order[f["kind"]], -(f["gbp_per_year"] or 0)))


def _day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%B}"


def history(
    h: HouseInsights,
    ins: Insights,
    ledger_days: list[Day],
    now: datetime,
    outlook: dict | None = None,
    known_lights: dict[str, dict] | None = None,
    watch: TariffWatch | None = None,
    saved: dict | None = None,
) -> dict:
    """Everything on the dashboard that changes hourly or slower."""
    tz, house = h.rates.tz, h.s.house
    elec, gas = h.meter.complete_days("electricity"), h.meter.complete_days("gas")
    temps = h.temps(now)
    loads = h.devices.loads() if h.devices else h.s.known_loads
    filled = gaps.fill(elec, ledger_days, h.timeline, loads, h.s.rules.scheduled, h.stats.means, h.rates)
    switched = lights(ledger_days, known_lights or {}, h.rates.fallback.peak_p)
    extra = {
        "battery": battery_savings(elec, h.rates),
        "full_price": full_price_year(elec, h.rates),
        "unusual": unusual_days(elec, gas, temps, tz),
        "year_on_year": {"electricity": year_on_year(elec), "gas": year_on_year(gas)},
        "week": week_shape(elec),
        "categories": categories(ledger_days),
        "category_trend": category_trend(ledger_days, h.timeline, filled),
        "filled": {day: {k: x[k] for k in ("kwh", "gbp", "slots")} for day, x in filled.items() if x["slots"]},
        "unexplained": unexplained_by_hour(h.timeline),
        "outlook": outlook or {},
        "lights": [x for x in switched if not x.get("signal")],
        "linked": [x for x in switched if x.get("signal")],
        "car_30d": car_days(elec),
        "cars": None,
        "appliances": appliances(h),
        "devices": h.devices.view()["devices"] if h.devices else [],
        "average_p": unit_price(elec, 30),
    }
    matched = {}
    if h.cars is not None and (sessions := h.cars.sessions):
        rows = [r for d in elec if has_split(d) for r in d.rows]
        matched = match(rows, sessions)
        since = sessions[0].start.astimezone(tz).date().isoformat()
        extra["cars"] = {"since": since, "charges": charges(rows, matched)}
    t = h.rates.fallback
    return {
        "generated": now.isoformat(),
        "timezone": h.s.timezone,
        "tariff": {
            "full_p": t.peak_p,
            "cheap_p": t.offpeak_p,
            "cheap_from": t.offpeak_start,
            "cheap_to": t.offpeak_end,
            "standing_p": t.standing_p_per_day,
            "source": watch.source if watch else "config",
            "coming": watch.coming if watch else None,
            "history": billed_prices(elec),
        },
        "gas_model": gas_model(gas, temps),
        "filling": h.meter.filling,
        "backup": saved,
        "sources": {
            "electricity_to": elec[-1].day.isoformat() if elec else None,
            "electricity_from": elec[0].day.isoformat() if elec else None,
            "electricity_costs_from": next((d.day.isoformat() for d in elec if has_split(d)), None),
            "gas_to": gas[-1].day.isoformat() if gas else None,
            "gas_from": gas[0].day.isoformat() if gas else None,
            "outdoor_from": min(temps).isoformat() if temps else None,
            "rooms": {n: max(m).isoformat() if (m := h.stats.means.get(e)) else None for n, e in house.rooms.items()},
        },
        "insights": {k: {"value": v, **a} for k, (v, a) in ins.items()},
        "findings": findings(ins, extra),
        "days": day_records(h, now, matched),
        "recent": recent_hours(h, now),
        **extra,
    }


def live(
    day: Day,
    power: dict[str, float],
    as_of: datetime,
    insights: Insights,
    standing_p: float,
    now: datetime,
    devices: dict[str, float] | None = None,
    total_w: float | None = None,
) -> dict:
    """Everything on the dashboard that changes with each poll."""
    return {
        "generated": now.isoformat(),
        "as_of": as_of.isoformat(),
        "day": day.day,
        "power": {c: round(w) for c, w in power.items()},
        "devices": {e: round(w, 1) for e, w in (devices or {}).items()},
        "total_w": None if total_w is None else round(total_w),
        "kwh": {c: _r(v, 3) for c, v in day.kwh.items()},
        "gbp": {c: _r(v / 100, 3) for c, v in day.pence.items()},
        "standing_gbp": _r(standing_p / 100),
        "boils": len(day.kettle_starts),
        "sunrise": day.sunrise,
        "sunset": day.sunset,
        "insights": {k: {"value": v, **a} for k, (v, a) in insights.items()},
    }
