"""Insights from the daily history: how weather, darkness and habit shape the house's use."""

from __future__ import annotations

from datetime import datetime, tzinfo
from math import sqrt
from statistics import mean

from .ledger import Day

FULL_DAY = 0.9 * 8640  # samples a day needs to count as complete (a 23-hour clock-change day still does)
WINDOW = 30  # days for averages
MODEL_DAYS = 90  # days for the weather model
MIN_MODEL_DAYS = 10


def total_kwh(d: Day) -> float:
    return sum(d.kwh.values())


def _full(days: list[Day]) -> list[Day]:
    return [d for d in days if d.samples >= FULL_DAY]


def _typical_hours(days: list[Day]) -> list[float] | None:
    """Average kWh in each hour. Days from before the hourly profile was recorded, or that only have part
    of one, are left out."""
    whole = [d for d in days if sum(d.hourly_kwh) >= 0.95 * total_kwh(d)]
    return [mean(d.hourly_kwh[h] for d in whole) for h in range(24)] if whole else None


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(x, nd)


def least_squares(rows: list[list[float]], ys: list[float]) -> tuple[list[float], list[float]] | None:
    """Coefficients and their standard errors. None if the columns can't be told apart."""
    n, k = len(rows), len(rows[0])
    if n <= k + 2:
        return None
    a = [[sum(r[i] * r[j] for r in rows) for j in range(k)] for i in range(k)]
    b = [sum(r[i] * y for r, y in zip(rows, ys, strict=True)) for i in range(k)]
    # Invert by Gauss-Jordan: the inverse gives the standard errors too.
    m = [a[i] + [1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    for c in range(k):
        p = max(range(c, k), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-9 * max(1.0, abs(a[c][c])):
            return None
        m[c], m[p] = m[p], m[c]
        m[c] = [v / m[c][c] for v in m[c]]
        for r in range(k):
            if r != c and m[r][c]:
                f = m[r][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c], strict=True)]
    inv = [row[k:] for row in m]
    coef = [sum(inv[i][j] * b[j] for j in range(k)) for i in range(k)]
    resid = [y - sum(c * x for c, x in zip(coef, r, strict=True)) for r, y in zip(rows, ys, strict=True)]
    var = sum(e * e for e in resid) / (n - k)
    return coef, [sqrt(max(0.0, var * inv[i][i])) for i in range(k)]


def fit_line(pts: list[tuple[float, float]]) -> dict | None:
    """Least-squares line through (x, y), or None where x hardly varies."""
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx / len(xs) < 0.25:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
    base = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - base - slope * x) ** 2 for x, y in pts)
    return {"slope": slope, "base": base, "r2": 1 - ss_res / ss_tot if ss_tot else 0.0}


def weather_model(days: list[Day]) -> dict | None:
    """Fit daily energy (car charging left out) against heating degree days: kWh = base + slope * HDD.
    The slope is the extra energy for each degree colder, once it is cold enough to need heat."""
    pts = [
        (d.degree_days, total_kwh(d) - d.kwh.get("ev", 0.0))
        for d in _full(days)[-MODEL_DAYS:]
        if d.temp_n >= 0.8 * d.samples and d.degree_days is not None
    ]
    if len(pts) < MIN_MODEL_DAYS:
        return None
    line = fit_line(pts)
    if line is None:  # too little spread in temperature (mid-summer)
        return None
    return {"kwh_per_degree": line["slope"], "base_kwh": line["base"], "r2": line["r2"], "days": len(pts)}


def _minutes_after_sunset(d: Day) -> float | None:
    if not (d.evening_lights_on and d.sunset):
        return None
    return (datetime.fromisoformat(d.evening_lights_on) - datetime.fromisoformat(d.sunset)).total_seconds() / 60


def insights(
    days: list[Day], today: Day | None, as_of: datetime, tz: tzinfo, standing_p: float, floor_w: float | None
) -> dict[str, tuple[float | str | None, dict]]:
    """Sensor states and attributes, keyed by sensor.
    ``as_of`` is the time ``today`` has been counted up to, which trails the clock."""
    out: dict[str, tuple[float | str | None, dict]] = {}
    recent = _full(days)[-WINDOW:]
    yesterday = days[-1] if days else None

    # Energy and cost averages, the typical day's shape, and where the energy goes.
    if recent:
        kwh = [total_kwh(d) for d in recent]
        cost = [(sum(d.pence.values()) + standing_p) / 100 for d in recent]
        cats = sorted({c for d in recent for c in d.kwh})
        all_kwh = sum(kwh)
        profile = _typical_hours(recent)
        lights: dict[str, dict] = {}
        for d in recent:
            for eid, st in d.switches.items():
                x = lights.setdefault(eid, {"kwh": 0.0, "on_hours": 0.0, "starts": 0})
                x["kwh"] += st.get("kwh", 0.0)
                x["on_hours"] += st.get("on_minutes", 0.0) / 60
                x["starts"] += st.get("starts", 0)
        dark = [d for d in recent if d.dark_hours > 0]
        lighting_kwh = sum(d.kwh.get("lighting", 0.0) for d in dark)
        out["average_daily_cost"] = (
            round(mean(cost), 2),
            {
                "days": len(recent),
                "average_kwh_30d": _r(mean(kwh)),
                "average_kwh_7d": _r(mean(kwh[-7:])),
                "share_30d": {c: round(100 * sum(d.kwh.get(c, 0.0) for d in recent) / all_kwh, 1) for c in cats}
                if all_kwh
                else {},
                "hourly_profile_kwh": [round(x, 3) for x in profile] if profile else None,
                "lighting_kwh_per_dark_hour": _r(lighting_kwh / sum(d.dark_hours for d in dark), 3) if dark else None,
                "lights_30d": {
                    eid: {k: round(v, 2) for k, v in x.items()}
                    for eid, x in sorted(lights.items(), key=lambda kv: -kv[1]["kwh"])
                },
            },
        )
        total_pence = sum(sum(d.pence.values()) for d in recent)
        if floor_w is not None and all_kwh:
            out["always_on_annual_cost"] = (
                round(floor_w / 1000 * 8766 * total_pence / all_kwh / 100),
                {"always_on_w": round(floor_w), "average_p_per_kwh": round(total_pence / all_kwh, 2)},
            )
        if today is not None and profile:
            local = as_of.astimezone(tz)
            typical = sum(profile[: local.hour]) + profile[local.hour] * (local.minute * 60 + local.second) / 3600
            so_far = total_kwh(today)
            out["energy_today_vs_typical"] = (
                _r(100 * (so_far - typical) / typical, 1) if typical > 0.1 else None,
                {"today_kwh": _r(so_far), "typical_by_now_kwh": _r(typical)},
            )

    # How the weather drives use.
    model = weather_model(days)
    attrs: dict = {"days": len(_full(days)[-MODEL_DAYS:])}
    if model:
        attrs = {
            "base_kwh_per_day": _r(model["base_kwh"]),
            "r2": _r(model["r2"]),
            "days": model["days"],
        }
    out["weather_sensitivity"] = (_r(model["kwh_per_degree"], 3) if model else None, attrs)
    # Judge yesterday against the days before it, so an odd day doesn't shift its own baseline.
    before = weather_model(days[:-1])
    if before and yesterday is not None and yesterday.degree_days is not None and yesterday.samples >= FULL_DAY:
        expected = before["base_kwh"] + before["kwh_per_degree"] * yesterday.degree_days
        actual = total_kwh(yesterday) - yesterday.kwh.get("ev", 0.0)
        out["yesterday_vs_weather"] = (
            _r(100 * (actual - expected) / expected, 1) if expected > 0 else None,
            {
                "actual_kwh": _r(actual),
                "expected_kwh": _r(expected),
                "mean_temperature": _r(yesterday.temp_mean, 1),
                "degree_days": _r(yesterday.degree_days),
            },
        )

    # Today's conditions.
    if today is not None:
        out["heating_degree_days_today"] = (_r(today.degree_days), {})
        out["daylight_hours_today"] = (today.daylight_hours, {"sunrise": today.sunrise, "sunset": today.sunset})
        out["dark_energy_today"] = (
            _r(today.dark_kwh, 3),
            {
                "dark_hours": _r(today.dark_hours),
                "share": _r(100 * today.dark_kwh / t, 1) if (t := total_kwh(today)) else None,
            },
        )
        offsets = [m for d in recent if (m := _minutes_after_sunset(d)) is not None]
        luxes = [d.evening_lights_lux for d in recent if d.evening_lights_lux is not None]
        out["evening_lights_on"] = (
            today.evening_lights_on,
            {
                "minutes_after_sunset": _r(_minutes_after_sunset(today), 0),
                "outdoor_lux": _r(today.evening_lights_lux, 0),
                "typical_minutes_after_sunset": _r(mean(offsets), 0) if offsets else None,
                "typical_outdoor_lux": _r(mean(luxes), 0) if luxes else None,
            },
        )
    return out
