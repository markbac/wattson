"""What the house will use, from how it has behaved and the weather to come; and what the weather does to it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from math import sqrt
from statistics import mean, pstdev, quantiles

from .house import DayTemps, degree_days, expected_gas, gas_level, gas_model
from .meter import MeterDay
from .weather import Hour

AHEAD_DAYS = 14
LIKELY = 1.28  # eight days in ten fall within this many standard deviations
LIGHT_BASE_C = 15.5
EVENING = 16.0  # hours of daylight above which lighting no longer matters
SOLAR_SIZES = [2, 3, 4, 5, 6]  # kWp
SOLAR_YIELD = 0.92  # kWh from each kWp for each kWh/m2 of sunshine on the flat: a tilted roof less the usual losses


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


@dataclass
class HouseModel:
    """Daily house electricity, car left out, from the weekend, the cold and the dark evenings."""

    coef: list[float]
    sigma: float
    days: int
    daylight: Callable[[date], float]

    @staticmethod
    def row(d: date, temps: list[float], daylight: Callable[[date], float]) -> list[float]:
        return [1.0, float(d.weekday() >= 5), degree_days(temps, LIGHT_BASE_C), max(0.0, EVENING - daylight(d))]

    @classmethod
    def fit(cls, home: dict[date, float], temps: DayTemps, daylight: Callable[[date], float]) -> HouseModel | None:
        days = [d for d in sorted(home) if d in temps]
        if len(days) < 28:
            return None
        rows = [cls.row(d, temps[d], daylight) for d in days]
        ys = [home[d] for d in days]
        fitted = least_squares(rows, ys)
        if fitted is None:
            return None
        coef = fitted[0]
        resid = [y - sum(c * x for c, x in zip(coef, r, strict=True)) for r, y in zip(rows, ys, strict=True)]
        return cls(coef, pstdev(resid), len(days), daylight)

    def expect(self, d: date, temps: list[float]) -> float:
        return max(0.0, sum(c * x for c, x in zip(self.coef, self.row(d, temps, self.daylight), strict=True)))


def by_day(hours: dict[datetime, float], tz: tzinfo) -> DayTemps:
    out: DayTemps = defaultdict(list)
    for t, v in hours.items():
        out[t.astimezone(tz).date()].append(v)
    return {d: v for d, v in out.items() if len(v) >= 20}


@dataclass
class Prices:
    """Pounds per kWh, and pounds a day for being connected."""

    house: float
    car: float
    gas: float
    standing: float


def next_days(
    today: date,
    ahead: DayTemps,
    normal: Callable[[date], list[float]],
    gas: list[MeterDay],
    home: dict[date, float],
    car: list[float],
    temps: DayTemps,
    daylight: Callable[[date], float],
    prices: Prices,
) -> list[dict]:
    """Each of the next two weeks: use, cost, and the range eight days in ten should fall in."""
    g, h = gas_model(gas, temps), HouseModel.fit(home, temps, daylight)
    if h is None:
        return []
    level = gas_level(g, gas, temps) if g else 1.0
    car_mean, car_sd = (mean(car), pstdev(car)) if car else (0.0, 0.0)
    out = []
    for i in range(1, AHEAD_DAYS + 1):
        d = today + timedelta(days=i)
        t, forecast = ahead.get(d), d in ahead
        if t is None:
            usual = normal(d)
            if not usual:
                break
            t = [mean(usual)]
        house_kwh = h.expect(d, t)
        gas_kwh = level * expected_gas(g, t) if g else 0.0
        # Forecasts of the temperature get worse with distance, from about 1 to 3 °C.
        temp_miss = min(3.0, 1.0 + 0.2 * i) if forecast else 3.0
        gas_sd = sqrt(g["sigma"] ** 2 + (g["slope"] * temp_miss) ** 2) if g and mean(t) < g["balance"] else 0.0
        if g and not gas_sd:
            gas_sd = 0.5 * g["sigma"]
        sd = sqrt((h.sigma * prices.house) ** 2 + (gas_sd * prices.gas) ** 2 + (car_sd * prices.car) ** 2)
        cost = house_kwh * prices.house + gas_kwh * prices.gas + car_mean * prices.car + prices.standing
        out.append(
            {
                "d": d.isoformat(),
                "temp": round(mean(t), 1),
                "low": round(min(t), 1) if forecast else None,
                "forecast": forecast,
                "house": round(house_kwh, 1),
                "gas": round(gas_kwh, 1),
                "car": round(car_mean, 1),
                "house_gbp": round(house_kwh * prices.house, 2),
                "gas_gbp": round(gas_kwh * prices.gas, 2),
                "car_gbp": round(car_mean * prices.car, 2),
                "standing_gbp": round(prices.standing, 2),
                "gbp": round(cost, 2),
                "lo": round(max(prices.standing, cost - LIKELY * sd), 2),
                "hi": round(cost + LIKELY * sd, 2),
            }
        )
    return out


def year_ahead(
    today: date,
    normal: Callable[[date], list[float]],
    gas: list[MeterDay],
    home: dict[date, float],
    car: list[float],
    temps: DayTemps,
    daylight: Callable[[date], float],
    prices: Prices,
) -> dict | None:
    """The next twelve whole months in average weather, and in the mild and cold years of the past."""
    g, h = gas_model(gas, temps), HouseModel.fit(home, temps, daylight)
    years = len(normal(today))
    if g is None or h is None or years < 5:
        return None
    level = gas_level(g, gas, temps)
    car_kwh = mean(car) if car else 0.0
    start = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    months, totals = [], [0.0] * years
    for _ in range(12):
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        days = [start + timedelta(days=i) for i in range((end - start).days)]
        past = [normal(d) for d in days]
        each = []  # this month's gas in the weather of each past year
        for y in range(years):
            each.append(level * sum(expected_gas(g, [p[y]]) for p in past))
        house = sum(h.expect(d, p) for d, p in zip(days, past, strict=True))
        fixed = house * prices.house + car_kwh * len(days) * prices.car + prices.standing * len(days)
        costs = [fixed + e * prices.gas for e in each]
        totals = [a + b for a, b in zip(totals, costs, strict=True)]
        lo, hi = _tenths(costs)
        months.append(
            {
                "m": start.strftime("%Y-%m"),
                "house": round(house),
                "gas": round(mean(each)),
                "car": round(car_kwh * len(days)),
                "house_gbp": round(house * prices.house, 2),
                "gas_gbp": round(mean(each) * prices.gas, 2),
                "car_gbp": round(car_kwh * len(days) * prices.car, 2),
                "standing_gbp": round(prices.standing * len(days), 2),
                "gbp": round(mean(costs)),
                "lo": round(lo),
                "hi": round(hi),
            }
        )
        start = end
    lo, hi = _tenths(totals)
    return {"months": months, "gbp": round(mean(totals)), "lo": round(lo), "hi": round(hi), "years": years}


def _tenths(xs: list[float]) -> tuple[float, float]:
    q = quantiles(xs, n=10, method="inclusive")
    return q[0], q[-1]


def track_record(
    gas: list[MeterDay],
    home: dict[date, float],
    temps: DayTemps,
    daylight: Callable[[date], float],
    n: int = 28,
    most: int = 10,
) -> dict | None:
    """How far out each past four weeks would have been, predicted only from what came before it.
    The weather is taken as known, so this is the error in the house's habits, not in the weather forecast."""
    out: dict = {"days": n}
    use = {"gas": {d.day: d.kwh for d in gas}, "house": home}
    for fuel, actual in use.items():
        days = [d for d in sorted(actual) if d in temps]
        misses, daily = [], []
        for k in range(most):
            end = len(days) - n * k
            test, before = days[max(0, end - n) : end], days[: max(0, end - n)]
            if len(test) < n or len(before) < 60:
                break
            if fuel == "gas":
                earlier = [d for d in gas if d.day < test[0]]
                g = gas_model(earlier, temps)
                if not g:
                    continue
                level = gas_level(g, earlier, temps)
                guess = [level * expected_gas(g, temps[d]) for d in test]
            else:
                h = HouseModel.fit({d: actual[d] for d in before}, temps, daylight)
                if not h:
                    continue
                guess = [h.expect(d, temps[d]) for d in test]
            real = [actual[d] for d in test]
            misses.append(100 * (sum(guess) / sum(real) - 1))
            daily.append(mean(abs(a - b) for a, b in zip(guess, real, strict=True)))
        if misses:
            out[fuel] = {
                "months_tested": len(misses),
                "typical_miss_percent": round(mean(abs(x) for x in misses)),
                "latest_miss_percent": round(misses[0]),
                "daily_miss_kwh": round(daily[0], 1),
            }
    return out if "gas" in out or "house" in out else None


# What the weather does


def gas_drivers(gas: list[MeterDay], temps: DayTemps, weather: dict[date, Hour]) -> dict:
    """What wind and sunshine do to the heating, on top of the cold. Only effects clear of the noise."""
    model = gas_model(gas, temps)
    if not model:
        return {}
    days = [d for d in gas if d.day in temps and d.day in weather and mean(temps[d.day]) < model["balance"] - 1]
    if len(days) < 60:
        return {}
    cold = [degree_days(temps[d.day], model["balance"]) for d in days]
    wind = [weather[d.day].wind for d in days]
    sun = [weather[d.day].sun * 24 / 1000 for d in days]  # kWh/m2 over the day
    usual_wind = mean(wind)
    rows = [[1.0, c, c * (w - usual_wind), s] for c, w, s in zip(cold, wind, sun, strict=True)]
    fitted = least_squares(rows, [d.kwh for d in days])
    if not fitted:
        return {}
    coef, err = fitted
    out: dict = {"days": len(days)}
    typical = mean(d.kwh for d in days)
    if coef[2] > 2 * err[2]:
        windy = quantiles(wind, n=10)[-1]  # one day in ten is windier than this
        more = coef[2] * (windy - usual_wind) * mean(cold)
        out["wind"] = {
            "percent": round(100 * more / typical),
            "kwh": round(more, 1),
            "usual_mph": round(usual_wind * 2.237),
            "windy_mph": round(windy * 2.237),
        }
    if -coef[3] > 2 * err[3]:
        q = quantiles(sun, n=10)
        out["sun"] = {"kwh": round(-coef[3] * (q[-1] - q[0]), 1)}  # a bright day against a dull one
    return out


def weather_adjusted_change(gas: list[MeterDay], temps: DayTemps, n: int = 60) -> dict | None:
    """The last ``n`` days' gas against what last winter's house would have used in the same weather."""
    usable = [d for d in gas if d.day in temps]
    recent = usable[-n:]
    if len(recent) < n:
        return None
    old = [d for d in usable if d.day < recent[0].day - timedelta(days=120)]
    model = gas_model(old, temps) if len(old) >= 120 else None
    if not model or model["r2"] < 0.6:
        return None
    would = sum(expected_gas(model, temps[d.day]) for d in recent)
    used = sum(d.kwh for d in recent)
    return {"days": n, "kwh": round(used), "would_have_kwh": round(would), "change": round(100 * (used / would - 1))}


def solar_savings(
    use: dict[datetime, float], sun: dict[datetime, Hour], price: Callable[[datetime], float]
) -> list[dict]:
    """What solar panels would have made and saved in the last year, against the house's real hours."""
    hours = [t for t in use if t in sun]
    if len(hours) < 300 * 24:
        return []  # sunshine is so seasonal that part of a year would mislead
    hours = sorted(hours)[-365 * 24 :]
    scale = 365 * 24 / len(hours)
    out = []
    for size in SOLAR_SIZES:
        made = used = saved = 0.0
        for t in hours:
            m = size * sun[t].sun / 1000 * SOLAR_YIELD
            u = min(m, use[t])
            made, used, saved = made + m, used + u, saved + u * price(t)
        out.append(
            {
                "kwp": size,
                "made_kwh": round(made * scale),
                "used_kwh": round(used * scale),
                "exported_kwh": round((made - used) * scale),
                "saved_gbp": round(saved * scale / 100),
            }
        )
    return out
