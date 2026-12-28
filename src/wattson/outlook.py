"""Puts the forecast together: gathers what the house has done and the weather, and turns the result into sensors."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from . import forecast, sun
from .house import HouseInsights, Insights, hourly, unit_price
from .weather import Hour


def daily_weather(hours: dict[datetime, Hour], tz) -> dict[date, Hour]:
    out: dict[date, list[Hour]] = {}
    for t, h in hours.items():
        out.setdefault(t.astimezone(tz).date(), []).append(h)
    return {
        d: Hour(*(sum(getattr(h, f) for h in v) / len(v) for f in ("temp", "wind", "sun")))
        for d, v in out.items()
        if len(v) >= 20
    }


def prices(h: HouseInsights) -> forecast.Prices | None:
    elec, gas = h.meter.complete_days("electricity"), h.meter.complete_days("gas")
    recent = [d for d in elec if d.pence is not None][-28:]
    home = sum(d.kwh - d.ev_kwh for d in recent)
    if len(recent) < 7 or home <= 0:
        return None
    ev, ev_p = sum(d.ev_kwh for d in recent), sum(r.ev_pence for d in recent for r in d.rows)
    standing = recent[-1].standing or h.rates.fallback.standing_p_per_day
    return forecast.Prices(
        house=(sum(d.pence for d in recent) - ev_p) / home / 100,
        car=(ev_p / ev if ev else h.rates.fallback.offpeak_p) / 100,
        gas=(h.fixed_gas_p or unit_price(gas) or 0.0) / 100,
        standing=(standing + (gas[-1].standing if gas else 0.0)) / 100,
    )


def build(h: HouseInsights, now: datetime) -> tuple[Insights, dict]:
    """Sensors, and the fuller picture for the dashboard."""
    tz = h.rates.tz
    p = prices(h)
    if p is None:
        return {}, {}
    today = now.astimezone(tz).date()
    gas, temps = h.meter.complete_days("gas"), h.temps(now)
    home, car = h.split_days()
    car_recent = [car.get(d, 0.0) for d in sorted(home)[-56:]]
    lat, lon = h.lat if h.lat is not None else 52.0, h.lon or 0.0
    lengths: dict[date, float] = {}

    def daylight(d: date) -> float:
        if d not in lengths:
            lengths[d] = sun.daylight_hours(d, lat, lon, tz)
        return lengths[d]

    w = h.weather
    ahead = {d: [t] for d, t in h.forecast.items()}
    if w is not None:
        ahead |= forecast.by_day(w.temperatures(w.ahead), tz)

    def normal(d: date) -> list[float]:
        return w.normal(d) if w is not None else []

    extra: dict = {
        "days": forecast.next_days(today, ahead, normal, gas, home, car_recent, temps, daylight, p),
        "year": forecast.year_ahead(today, normal, gas, home, car_recent, temps, daylight, p),
        "record": forecast.track_record(gas, home, temps, daylight),
        "adjusted": forecast.weather_adjusted_change(gas, temps),
        "weather_service": w is not None,
        "prices": {"house": round(p.house, 4), "car": round(p.car, 4), "gas": round(p.gas, 4)},
    }
    if w is not None:
        extra["drivers"] = forecast.gas_drivers(gas, temps, daily_weather(w.past, tz))
        use = {
            t: max(0.0, k - h.charger_kwh(t))
            for t, k in hourly(
                [r for r in h.meter.rows["electricity"].values() if r.pence is None and h.charger_known(r.at)]
            ).items()
        }
        split: dict[datetime, list[float]] = {}
        for r in h.meter.rows["electricity"].values():
            if r.pence is not None:
                split.setdefault(r.at.replace(minute=0), []).append(r.kwh - r.ev_kwh)
        use |= {t: sum(v) for t, v in split.items() if len(v) == 2}
        extra["solar"] = forecast.solar_savings(use, w.past, h.rates.pence)

    out: Insights = {}
    days = extra["days"]
    if days:
        out["forecast_tomorrow"] = (
            days[0]["gbp"],
            {k: days[0][k] for k in ("temp", "house", "gas", "car", "lo", "hi")},
        )
    if len(days) >= 7:
        week = days[:7]
        coldest = min(week, key=lambda d: d["temp"])
        out["forecast_7_days"] = (
            round(sum(d["gbp"] for d in week), 2),
            {
                "electricity_kwh": round(sum(d["house"] + d["car"] for d in week), 1),
                "gas_kwh": round(sum(d["gas"] for d in week), 1),
                "coldest_day": coldest["d"],
                "coldest_mean_c": coldest["temp"],
                "days": [{"date": d["d"], "cost": d["gbp"], "temperature": d["temp"]} for d in week],
            },
        )
    if y := extra["year"]:
        out["forecast_year"] = (y["gbp"], {"mild_year_gbp": y["lo"], "cold_year_gbp": y["hi"]})
    return out, extra


def price_now(rates, planned: list[tuple[datetime, datetime]], now: datetime) -> Insights:
    """Whether electricity is cheap at this moment, and until or from when."""
    from .tariff import half_hour

    cut = (rates.fallback.peak_p + rates.fallback.offpeak_p) / 2
    half = timedelta(minutes=30)
    slots = set()
    for a, b in planned:
        t = half_hour(a)
        while t < b:
            slots.add(t)
            t += half
    start = half_hour(now)
    cheap = [rates.pence(start + i * half) < cut or start + i * half in slots for i in range(96)]
    change = next((start + i * half for i in range(96) if cheap[i] != cheap[0]), None)
    price = rates.fallback.offpeak_p if start in slots else rates.pence(start)
    iso = change.astimezone(rates.tz).isoformat() if change else None
    attrs = {"until" if cheap[0] else "next_cheap_from": iso}
    attrs["planned_car_charging"] = [
        {"from": a.astimezone(rates.tz).isoformat(), "to": b.astimezone(rates.tz).isoformat()}
        for a, b in sorted(planned)
    ]
    return {
        "price_now": (round(price, 2), attrs),
        "cheap_now": ("ON" if cheap[0] else "OFF", {k: v for k, v in attrs.items() if k != "planned_car_charging"}),
    }
