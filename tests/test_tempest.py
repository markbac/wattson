from datetime import UTC, datetime, timedelta

import httpx
import pytest

from wattson.tempest import Tempest, TempestError, Weather

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
STATIONS = {
    "stations": [
        {"station_id": 1, "latitude": 51.5, "longitude": -0.1, "devices": [{"device_id": 11, "device_type": "HB"}]},
        {"station_id": 1, "latitude": 51.5, "longitude": -0.1, "devices": [{"device_id": 12, "device_type": "ST"}]},
        {"station_id": 2, "latitude": 52.0, "longitude": -1.0, "devices": [{"device_id": 21, "device_type": "ST"}]},
    ]
}


def obs(t, temp, lux):
    return [int(t.timestamp()), 0, 1, 2, 180, 3, 1010, temp, 80, lux, 0, 0, 0, 0, 0, 0, 2.6, 1]


def client(seen, down=()):
    def handle(r):
        seen.append(r.url)
        assert r.url.params["token"] == "tok"
        if r.url.path.endswith("/stations"):
            return httpx.Response(200, json=STATIONS)
        device = int(r.url.path.rsplit("/", 1)[1])
        if device in down:
            return httpx.Response(500)
        temp = {12: 4.0, 21: 6.0}[device]
        return httpx.Response(200, json={"obs": [obs(T0, temp, 100), obs(T0 + timedelta(seconds=65), temp + 1, 50)]})

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_stations_are_averaged_minute_by_minute():
    seen = []
    t = Tempest("tok", client=client(seen))
    readings = t.readings(T0, T0 + timedelta(minutes=5))
    assert t.device_ids == [12, 21]  # hubs skipped
    assert (t.latitude, t.longitude) == (51.5, -0.1)
    assert [(r.at, r.temp_c, r.lux) for r in readings] == [
        (T0, 5.0, 100),
        (T0 + timedelta(minutes=1), 6.0, 50),
    ]


def test_configured_station_only_and_long_ranges_are_split():
    seen = []
    t = Tempest("tok", [2], client=client(seen))
    t.readings(T0, T0 + timedelta(days=2, hours=1))
    assert t.device_ids == [21]
    assert sum("/observations/" in str(u) for u in seen) == 3


def test_offline_station_does_not_stop_the_others():
    t = Tempest("tok", client=client([], down={12}))
    assert [r.temp_c for r in t.readings(T0, T0 + timedelta(minutes=5))] == [6.0, 7.0]


def test_no_sensors_is_an_error():
    t = Tempest("tok", [99], client=client([]))
    with pytest.raises(TempestError):
        t.discover()


def test_weather_lookup_goes_stale():
    t = Tempest("tok", client=client([]))
    w = Weather(t.readings(T0, T0 + timedelta(minutes=5)))
    assert w.temp(T0 + timedelta(seconds=30)) == 5.0
    assert w.temp(T0 + timedelta(minutes=10)) == 6.0
    assert w.temp(T0 + timedelta(hours=1)) is None
    assert w.temp(T0 - timedelta(seconds=1)) is None
