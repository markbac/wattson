"""Weather beyond the garden: past hours, 16 days ahead, and what is normal for the time of year.

Comes from Open-Meteo (free, no key), and only if turned on, because it has to be told roughly where the house is.
The position is rounded to a tenth of a degree, about 10 km.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from math import atan2, cos, degrees, radians, sin
from pathlib import Path
from statistics import mean

import httpx

log = logging.getLogger(__name__)
FORECAST = "https://api.open-meteo.com/v1/forecast"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
FIELDS = "temperature_2m,wind_speed_10m,shortwave_radiation,wind_direction_10m"
FORECAST_EVERY = timedelta(hours=3)
ARCHIVE_EVERY = timedelta(hours=12)
HISTORY = timedelta(days=430)
NORMAL_YEARS = 15
BIAS_DAYS = 60


@dataclass(frozen=True, slots=True)
class Hour:
    temp: float
    wind: float  # m/s at 10 m
    sun: float  # W/m2 on the flat
    dir: float | None = None  # degrees the wind comes from


def _hours(body: dict) -> dict[datetime, Hour]:
    h = body["hourly"]
    out = {}
    dirs = h.get("wind_direction_10m") or [None] * len(h["time"])
    rows = zip(h["time"], dirs, h["temperature_2m"], h["wind_speed_10m"], h["shortwave_radiation"], strict=True)
    for t, way, *v in rows:
        if None not in v:
            out[datetime.fromisoformat(t).replace(tzinfo=UTC)] = Hour(*map(float, v), way)
    return out


def daily_weather(hours: dict[datetime, Hour], tz: tzinfo) -> dict[date, Hour]:
    """Averages for each local day with a nearly full set of hours. Stronger winds count for more in the direction."""
    by_day: dict[date, list[Hour]] = defaultdict(list)
    for t, h in hours.items():
        by_day[t.astimezone(tz).date()].append(h)
    out = {}
    for d, v in by_day.items():
        if len(v) < 20:
            continue
        known = [(h.wind, radians(h.dir)) for h in v if h.dir is not None]
        east, north = sum(w * sin(a) for w, a in known), sum(w * cos(a) for w, a in known)
        way = degrees(atan2(east, north)) % 360 if east or north else None
        out[d] = Hour(mean(h.temp for h in v), mean(h.wind for h in v), mean(h.sun for h in v), way)
    return out


class OpenMeteo:
    def __init__(self, lat: float, lon: float, path: Path, client: httpx.Client | None = None):
        self._where = {"latitude": round(lat, 1), "longitude": round(lon, 1), "timezone": "GMT"}
        self.path = path
        self._client = client or httpx.Client(timeout=60)
        self.past: dict[datetime, Hour] = {}
        self.ahead: dict[datetime, Hour] = {}
        self.normals: dict[str, list[float]] = {}  # "MM-DD" -> that day's mean temperature in each past year
        self.bias = 0.0  # how much warmer the house's own sensor reads
        self._forecast_at = self._archive_at = datetime.min.replace(tzinfo=UTC)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("where") == self._where:  # moved house: start again
                dirs = raw.get("dirs") or [None] * len(raw["past"])
                self.past = {
                    datetime.fromtimestamp(t, UTC): Hour(*v, way)
                    for (t, *v), way in zip(raw["past"], dirs, strict=True)
                }
                self.normals = raw["normals"]

    def _get(self, url: str, **params) -> dict:
        r = self._client.get(url, params=self._where | {"wind_speed_unit": "ms"} | params)
        r.raise_for_status()
        return r.json()

    def refresh(self, now: datetime, own: dict[datetime, float]) -> None:
        if now - self._forecast_at >= FORECAST_EVERY:
            # The archive runs a few days late, so the forecast's own recent past fills the gap.
            hours = _hours(self._get(FORECAST, hourly=FIELDS, forecast_days=16, past_days=7))
            self.ahead = {t: h for t, h in hours.items() if t >= now}
            for t, h in hours.items():
                if t < now:
                    self.past.setdefault(t, h)
            self._forecast_at = now
        if now - self._archive_at >= ARCHIVE_EVERY:
            settled = [t for t in self.past if t < now - timedelta(days=8)]
            # Hours saved before wind direction was kept are fetched again, once.
            whole = (
                settled
                and min(settled) < now - HISTORY + timedelta(days=2)
                and any(self.past[t].dir is not None for t in settled)
            )
            start = max(settled) if whole else now - HISTORY
            end = now - timedelta(days=1)
            self.past |= _hours(self._get(ARCHIVE, hourly=FIELDS, start_date=_d(start), end_date=_d(end)))
            self.past = {t: h for t, h in self.past.items() if t >= now - HISTORY}
            if not self.normals:
                self._fetch_normals(now.year)
            self._archive_at = now
            self._save()
        pairs = [own[t] - h.temp for t, h in self.past.items() if t in own and t > now - timedelta(days=BIAS_DAYS)]
        self.bias = max(-3.0, min(3.0, mean(pairs))) if len(pairs) >= 100 else 0.0

    def _fetch_normals(self, year: int) -> None:
        body = self._get(
            ARCHIVE,
            daily="temperature_2m_mean",
            start_date=f"{year - NORMAL_YEARS}-01-01",
            end_date=f"{year - 1}-12-31",
        )["daily"]
        out: dict[str, list[float]] = defaultdict(list)
        for d, t in zip(body["time"], body["temperature_2m_mean"], strict=True):
            if t is not None and not d.endswith("02-29"):
                out[d[5:]].append(t)
        self.normals = dict(out)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "where": self._where,
            "past": [[int(t.timestamp()), h.temp, h.wind, h.sun] for t, h in sorted(self.past.items())],
            "dirs": [h.dir for _, h in sorted(self.past.items())],  # apart, so older versions can still read the rest
            "normals": self.normals,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    def temperatures(self, hours: dict[datetime, Hour]) -> dict[datetime, float]:
        """Temperatures as the house's own sensor would read them."""
        return {t: h.temp + self.bias for t, h in hours.items()}

    def normal(self, d: date) -> list[float]:
        """Mean temperature on this date in each of the past years."""
        key = "02-28" if (d.month, d.day) == (2, 29) else d.strftime("%m-%d")
        return [t + self.bias for t in self.normals.get(key, [])]


def _d(t: datetime) -> str:
    return t.date().isoformat()
