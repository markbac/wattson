from datetime import date, time
from zoneinfo import ZoneInfo

import pytest

from wattson.sun import daylight_hours, sun_times

LONDON = (51.5074, -0.1278)
TZ = ZoneInfo("Europe/London")


@pytest.mark.parametrize(
    ("d", "rise", "set_"),
    [
        (date(2026, 6, 21), "04:43", "21:21"),
        (date(2026, 12, 21), "08:04", "15:53"),
        (date(2026, 3, 20), "06:03", "18:13"),
    ],
)
def test_london_sunrise_and_sunset_within_two_minutes(d, rise, set_):
    def minutes(t):
        return t.hour * 60 + t.minute + t.second / 60

    r, s = sun_times(d, *LONDON, TZ)
    assert abs(minutes(r) - minutes(time.fromisoformat(rise))) < 2
    assert abs(minutes(s) - minutes(time.fromisoformat(set_))) < 2


def test_daylight_hours_and_polar_day():
    assert daylight_hours(date(2026, 12, 21), *LONDON, TZ) == pytest.approx(7.83, abs=0.05)
    svalbard = ZoneInfo("Arctic/Longyearbyen")
    assert daylight_hours(date(2026, 6, 21), 78.2, 15.6, svalbard) == 24
    assert daylight_hours(date(2026, 12, 21), 78.2, 15.6, svalbard) == 0
