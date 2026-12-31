"""What it takes to heat the house: the cold, the wind speed, the sunshine, and how cold it was the day before.

Fitted to the house's own gas use. Wind speed counts as it is, not as windy or calm: each extra mile an hour takes
heat out in proportion to how cold it is.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from math import ceil, sqrt
from statistics import mean, pstdev, stdev

from .analytics import least_squares
from .meter import MeterDay
from .weather import Hour

DayTemps = dict[date, list[float]]  # outdoor temperatures through each day
MPH = 2.237  # in one metre a second
MIN_HEATED_DAYS = 60
SURE = 2.0  # standard errors an effect has to be clear of nothing by
SURE_OF_EIGHT = 2.7  # the same, when picking the largest of eight directions
MIN_DIRECTION_DAYS = 10
COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def degree_days(temps: list[float], base: float) -> float:
    """Heating degree days: how far below ``base`` it was, on average."""
    return mean(max(0.0, base - t) for t in temps)


def _sunny(cold: float, w: Hour) -> float:
    """Sunshine that can stand in for heating, in kWh/m2: none of it when the heating is off anyway."""
    return w.sun * 24 / 1000 * min(1.0, cold / 3)


@dataclass(frozen=True)
class HeatModel:
    """kWh of gas a day. ``cold`` is for still air; wind, sun and the day before are on top of it."""

    balance: float  # °C below which the house needs heating
    base: float  # hot water and cooking
    cold: float  # for each degree
    wind: float  # for each degree and m/s
    sun: float  # for each kWh/m2, below nothing
    before: float  # for each degree the day before was colder
    sigma: float
    days: int

    @classmethod
    def fit(cls, gas: list[MeterDay], temps: DayTemps, weather: dict[date, Hour], balance: float) -> HeatModel | None:
        """None unless wind, sunshine or the day before clearly matters: temperature alone does as well then."""
        rows, ys = [], []
        for d in gas:
            if d.day in temps and d.day in weather:
                rows.append(cls._row(d.day, temps, weather, balance))
                ys.append(d.kwh)
        if sum(1 for r in rows if r[1] > 1) < MIN_HEATED_DAYS:
            return None
        signs = {2: 1, 3: -1, 4: 1}  # wind and a cold day before take more gas, sunshine less
        while signs:
            cols = [0, 1, *signs]
            fitted = least_squares([[r[c] for c in cols] for r in rows], ys)
            if fitted is None:
                return None
            sure = {c: signs[c] * k / e if e else 0.0 for c, k, e in list(zip(cols, *fitted, strict=True))[2:]}
            worst = min(sure, key=sure.get)
            if sure[worst] < SURE:
                del signs[worst]
                continue
            coef = [0.0] * 5
            for c, k in zip(cols, fitted[0], strict=True):
                coef[c] = k
            if coef[0] < 0 or coef[1] <= 0:
                return None
            resid = [y - sum(k * x for k, x in zip(coef, r, strict=True)) for r, y in zip(rows, ys, strict=True)]
            return cls(balance, *coef, pstdev(resid), len(rows))
        return None

    @staticmethod
    def _row(d: date, temps: DayTemps, weather: dict[date, Hour], balance: float) -> list[float]:
        c, w = degree_days(temps[d], balance), weather[d]
        before = temps.get(d - timedelta(days=1))
        return [1.0, c, c * w.wind, _sunny(c, w), degree_days(before, balance) - c if before else 0.0]

    def parts(self, d: date, temps: DayTemps, weather: dict[date, Hour]) -> dict[str, float]:
        """Heating for the day in kWh: for the cold, for the wind, and what the sunshine saves (below nothing)."""
        _, c, cw, s, b = self._row(d, temps, weather, self.balance)
        cold, wind = max(0.0, self.cold * c + self.before * b), self.wind * cw
        return {"cold": cold, "wind": wind, "sun": max(-(cold + wind), self.sun * s)}

    def expect(self, d: date, temps: DayTemps, weather: dict[date, Hour]) -> float:
        return self.base + sum(self.parts(d, temps, weather).values())

    def spread(self, cold: float, wind: float, temp_miss: float, wind_miss: float) -> float:
        """Standard deviation of a day's gas, with the weather forecast out by about this much."""
        if not cold:
            return 0.5 * self.sigma
        by_temp = (self.cold + self.wind * wind) * temp_miss
        return sqrt(self.sigma**2 + by_temp**2 + (self.wind * cold * wind_miss) ** 2)


def by_wind_speed(model: HeatModel, gas: list[MeterDay], temps: DayTemps, weather: dict[date, Hour], pounds: float):
    """Cost of a day's heating at each wind speed, one line per temperature, for a dull day after one like it.
    Goes no windier or colder than the days it learned from. ``pounds`` is for each kWh."""
    seen = [d.day for d in gas if d.day in temps and d.day in weather and mean(temps[d.day]) < model.balance]
    if not model.wind or not seen:
        return None
    mph = list(range(ceil(max(weather[d].wind for d in seen) * MPH) + 1))
    coldest = min(mean(temps[d]) for d in seen)
    lines = []
    for t in range(-12, int(ceil(model.balance)), 4):
        if t >= coldest - 1:
            c = model.balance - t
            lines.append({"t": t, "gbp": [round((model.cold + model.wind * v / MPH) * c * pounds, 2) for v in mph]})
    return {"mph": mph, "lines": lines}


def by_direction(model: HeatModel, gas: list[MeterDay], temps: DayTemps, weather: dict[date, Hour]) -> list[dict]:
    """Gas beyond what the temperature, wind speed and sunshine explain, by where the wind came from."""
    found = defaultdict(list)
    for d in gas:
        w = weather.get(d.day)
        if w and w.dir is not None and d.day in temps and degree_days(temps[d.day], model.balance) > 1:
            found[COMPASS[round(w.dir / 45) % 8]].append((d.kwh - model.expect(d.day, temps, weather), w.wind))
    out = []
    for name in COMPASS:
        if len(got := found[name]) < 2:
            continue
        extra = [x for x, _ in got]
        out.append(
            {
                "from": name,
                "days": len(got),
                "mph": round(mean(v for _, v in got) * MPH),
                "extra_kwh": round(mean(extra), 1),
                "clear": len(got) >= MIN_DIRECTION_DAYS
                and abs(mean(extra)) > SURE_OF_EIGHT * stdev(extra) / sqrt(len(got)),
            }
        )
    return out
