"""Where the sun is, so energy can be split into daylight and darkness. Accurate to about a minute."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from math import asin, atan2, cos, degrees, radians, sin

HORIZON = -0.833  # degrees: the sun's upper edge on the horizon, after refraction


def elevation(t: datetime, lat: float, lon: float) -> float:
    """Solar elevation in degrees at ``t`` (timezone-aware) for a place in decimal degrees."""
    n = t.astimezone(UTC).timestamp() / 86400 - 10957.5  # days since J2000.0
    mean_lon = 280.460 + 0.9856474 * n
    anomaly = radians(357.528 + 0.9856003 * n)
    ecl_lon = radians(mean_lon + 1.915 * sin(anomaly) + 0.020 * sin(2 * anomaly))
    obliquity = radians(23.439 - 0.0000004 * n)
    ra = atan2(cos(obliquity) * sin(ecl_lon), cos(ecl_lon))
    dec = asin(sin(obliquity) * sin(ecl_lon))
    sidereal = radians((280.46061837 + 360.98564736629 * n + lon) % 360)
    hour_angle = sidereal - ra
    phi = radians(lat)
    return degrees(asin(sin(phi) * sin(dec) + cos(phi) * cos(dec) * cos(hour_angle)))


def is_dark(t: datetime, lat: float, lon: float) -> bool:
    return elevation(t, lat, lon) < HORIZON


def _crossing(a: datetime, b: datetime, lat: float, lon: float) -> datetime:
    """Bisect the horizon crossing between ``a`` and ``b`` to the nearest few seconds."""
    up = elevation(a, lat, lon) < HORIZON  # True when looking for sunrise
    while (b - a).total_seconds() > 5:
        mid = a + (b - a) / 2
        if (elevation(mid, lat, lon) < HORIZON) == up:
            a = mid
        else:
            b = mid
        if b <= a:
            break
    return a + (b - a) / 2


def sun_times(d: date, lat: float, lon: float, tz: tzinfo) -> tuple[datetime | None, datetime | None]:
    """Sunrise and sunset on local date ``d``. None where the sun doesn't rise or set that day."""
    start = datetime.combine(d, time(), tz)
    end = datetime.combine(d + timedelta(days=1), time(), tz)
    step = timedelta(minutes=10)
    rise = set_ = None
    t, dark = start, is_dark(start, lat, lon)
    while t < end:
        nxt = min(t + step, end)
        nxt_dark = is_dark(nxt, lat, lon)
        if dark and not nxt_dark and rise is None:
            rise = _crossing(t, nxt, lat, lon)
        elif not dark and nxt_dark:
            set_ = _crossing(t, nxt, lat, lon)
        t, dark = nxt, nxt_dark
    return rise, set_


def daylight_hours(d: date, lat: float, lon: float, tz: tzinfo) -> float:
    """Hours the sun is up on local date ``d``."""
    rise, set_ = sun_times(d, lat, lon, tz)
    start = datetime.combine(d, time(), tz)
    end = datetime.combine(d + timedelta(days=1), time(), tz)
    if rise is None and set_ is None:
        return 0.0 if is_dark(start + (end - start) / 2, lat, lon) else (end - start).total_seconds() / 3600
    rise = rise or start
    set_ = set_ if set_ and set_ > rise else end
    return (set_ - rise).total_seconds() / 3600
