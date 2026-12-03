"""Outdoor temperature and light from Tempest weather stations, through the Tempest REST API.

Readings from several stations are averaged minute by minute.
"""

from __future__ import annotations

import bisect
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

log = logging.getLogger(__name__)
BASE = "https://swd.weatherflow.com/swd/rest"
CHUNK = timedelta(days=1)  # requests of up to a day come back at one-minute resolution
# Positions in an obs_st observation array.
OBS_TIME, OBS_TEMP, OBS_LUX = 0, 7, 9


class TempestError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Reading:
    at: datetime
    temp_c: float | None
    lux: float | None


def _mean(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


class Tempest:
    def __init__(self, token: str, station_ids: list[int] | None = None, client: httpx.Client | None = None):
        self._token = token
        self._stations = set(station_ids or [])
        self._client = client or httpx.Client(timeout=30)
        self.device_ids: list[int] = []
        self.latitude: float | None = None
        self.longitude: float | None = None

    def _get(self, path: str, **params) -> dict:
        r = self._client.get(BASE + path, params={**params, "token": self._token})
        r.raise_for_status()
        return r.json()

    def discover(self) -> None:
        """Find the Tempest sensor devices on the account (or on the configured stations)."""
        for st in self._get("/stations").get("stations") or []:
            if self._stations and st.get("station_id") not in self._stations:
                continue
            if self.latitude is None:
                self.latitude, self.longitude = st.get("latitude"), st.get("longitude")
            self.device_ids += [d["device_id"] for d in st.get("devices") or [] if d.get("device_type") == "ST"]
        if not self.device_ids:
            raise TempestError("No Tempest sensors found for this token.")
        log.info("Using %d Tempest sensor(s)", len(self.device_ids))

    def readings(self, start: datetime, end: datetime) -> list[Reading]:
        """One averaged reading per minute between ``start`` and ``end``."""
        if not self.device_ids:
            self.discover()
        by_minute: dict[int, list[tuple[float | None, float | None]]] = {}
        for device in self.device_ids:
            t = start
            while t < end:
                e = min(t + CHUNK, end)
                try:
                    body = self._get(
                        f"/observations/device/{device}", time_start=int(t.timestamp()), time_end=int(e.timestamp())
                    )
                except httpx.HTTPError as err:
                    # One offline station shouldn't stop the others.
                    log.warning("Tempest device %s: %s", device, type(err).__name__)
                    break
                for row in body.get("obs") or []:
                    if len(row) > OBS_LUX and row[OBS_TIME] is not None:
                        by_minute.setdefault(int(row[OBS_TIME]) // 60 * 60, []).append((row[OBS_TEMP], row[OBS_LUX]))
                t = e
        return [
            Reading(datetime.fromtimestamp(m, UTC), _mean([v[0] for v in vals]), _mean([v[1] for v in vals]))
            for m, vals in sorted(by_minute.items())
        ]


class Weather:
    """Recent readings, looked up by time. Gives None where the nearest reading is too old."""

    MAX_AGE = timedelta(minutes=20)

    def __init__(self, readings: list[Reading]):
        self._r = sorted(readings, key=lambda r: r.at)
        self._t = [r.at for r in self._r]

    def _at(self, t: datetime) -> Reading | None:
        i = bisect.bisect_right(self._t, t) - 1
        if i < 0 or t - self._t[i] > self.MAX_AGE:
            return None
        return self._r[i]

    def temp(self, t: datetime) -> float | None:
        r = self._at(t)
        return r.temp_c if r else None

    def lux(self, t: datetime) -> float | None:
        r = self._at(t)
        return r.lux if r else None

    @property
    def latest(self) -> Reading | None:
        return self._r[-1] if self._r else None
