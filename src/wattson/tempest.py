"""Outdoor temperature and light from Tempest weather stations: heard on the local network,
or fetched from the Tempest REST API.

Readings from several stations are averaged minute by minute.
"""

from __future__ import annotations

import bisect
import json
import logging
import socket
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

import httpx

log = logging.getLogger(__name__)
BASE = "https://swd.weatherflow.com/swd/rest"
CHUNK = timedelta(days=1)  # requests of up to a day come back at one-minute resolution
# Positions in an obs_st observation array.
OBS_TIME, OBS_TEMP, OBS_LUX = 0, 7, 9
UDP_PORT = 50222  # Tempest hubs broadcast observations here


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


ByMinute = dict[int, list[tuple[float | None, float | None]]]


def _number(x: object) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool) and isfinite(x)


def _add_obs(by_minute: ByMinute, row: list) -> None:
    if len(row) > OBS_LUX and row[OBS_TIME] is not None:
        by_minute.setdefault(int(row[OBS_TIME]) // 60 * 60, []).append((row[OBS_TEMP], row[OBS_LUX]))


def _averaged(by_minute: ByMinute, start: datetime, end: datetime) -> list[Reading]:
    lo, hi = start.timestamp(), end.timestamp()
    return [
        Reading(datetime.fromtimestamp(m, UTC), _mean([v[0] for v in vals]), _mean([v[1] for v in vals]))
        for m, vals in sorted(by_minute.items())
        if lo <= m < hi
    ]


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
        by_minute: ByMinute = {}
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
                    _add_obs(by_minute, row)
                t = e
        return _averaged(by_minute, start, end)


class TempestListener:
    """Collects the observations Tempest hubs broadcast on the local network each minute.

    Nothing is heard while Wattson is stopped, so there are no readings for that time.
    The port is shared, so Home Assistant's WeatherFlow integration can listen on the same machine.
    """

    KEEP = timedelta(hours=14)
    latitude = longitude = None  # broadcasts don't say where the station is

    def __init__(self, host: str = "", port: int = UDP_PORT):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        self._sock.bind((host, port))
        self._sock.settimeout(1)
        self._lock = threading.Lock()
        self._by_minute: dict[int, dict[str, tuple[float | None, float | None]]] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tempest-udp", daemon=True)

    @property
    def port(self) -> int:
        return self._sock.getsockname()[1]

    def start(self) -> None:
        self._thread.start()
        log.info("Listening for Tempest broadcasts on UDP port %d", self.port)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._sock.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self._sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                break
            self.receive(data)

    def receive(self, data: bytes) -> None:
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if not isinstance(msg, dict) or msg.get("type") != "obs_st":
            return
        serial = str(msg.get("serial_number"))
        rows = msg.get("obs")
        now = datetime.now(UTC).timestamp()
        with self._lock:
            # Anything on the network can send these, so take only what a station could have sent.
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, list) or len(row) <= OBS_LUX or not _number(row[OBS_TIME]):
                    continue
                if abs(row[OBS_TIME] - now) > self.KEEP.total_seconds():
                    continue
                temp, lux = row[OBS_TEMP], row[OBS_LUX]
                self._by_minute.setdefault(int(row[OBS_TIME]) // 60 * 60, {})[serial] = (
                    temp if _number(temp) and -60 <= temp <= 60 else None,
                    lux if _number(lux) and lux >= 0 else None,
                )
            self._by_minute = {m: v for m, v in self._by_minute.items() if m >= now - self.KEEP.total_seconds()}

    def readings(self, start: datetime, end: datetime) -> list[Reading]:
        """One averaged reading per minute between ``start`` and ``end``, from what has been heard."""
        with self._lock:
            by_minute = {m: list(v.values()) for m, v in self._by_minute.items()}
        return _averaged(by_minute, start, end)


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
