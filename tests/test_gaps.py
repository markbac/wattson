import json
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from wattson import gaps, main
from wattson.config import KnownLoad, ScheduledLoad, Settings, Tariff
from wattson.ledger import Day, Ledger
from wattson.meter import MeterDay
from wattson.models import Sample
from wattson.octopus import HalfHour
from wattson.tariff import Rates
from wattson.timeline import Timeline
from wattson.views import category_trend

LONDON = ZoneInfo("Europe/London")
HALF = timedelta(minutes=30)
DAY = date(2026, 12, 28)
RATES = Rates(Tariff(), LONDON)
PLUG = KnownLoad("sensor.plug", "office")


def settled(d=DAY, kwh=0.5, p=20.0, ev=None, tz=LONDON):
    """A day of equal half hours. ``ev`` is the car's kWh by half hour of the day."""
    start = datetime.combine(d, time(), tz).astimezone(UTC)
    end = datetime.combine(d + timedelta(days=1), time(), tz).astimezone(UTC)
    rows = []
    for i in range((end - start) // HALF):
        car = (ev or {}).get(i, 0.0)
        cost = None if p is None else (kwh + car) * p
        rows.append(HalfHour(start + i * HALF, kwh + car, cost, 0.9, car, car * (p or 0)))
    return MeterDay(d, rows, True)


def timeline(folder, day=DAY, until=288, watts=1000.0, first="2026-12-27"):
    """Records ``until`` steps of ``day``, and an earlier day so the record has begun."""
    for key, n in ((first, 288), (day.isoformat(), until)):
        rec = {"day": key, "n": [30] * n + [0] * (288 - n), "w": {"cooking": [watts] * n + [0.0] * (288 - n)}}
        (folder / f"{key}.json").write_text(json.dumps(rec | {"price": [None] * 48, "events": []}))
    return Timeline(folder, LONDON)


def means(watts, d=DAY, hours=range(24)):
    start = datetime.combine(d, time(), LONDON).astimezone(UTC)
    return {"sensor.plug": {start + timedelta(hours=h): watts for h in hours}}


def one(tmp_path, meter, tl=None, loads=(), scheduled=(), m=None, recorded=()):
    tl = tl or timeline(tmp_path, until=0)
    return gaps.fill([meter], list(recorded), tl, loads, scheduled, m or {}, RATES)


def test_a_missed_day_adds_up_to_the_bill_with_what_is_measured_taken_out(tmp_path):
    meter = settled(ev={0: 3.0, 1: 3.0})
    x = one(tmp_path, meter, loads=[PLUG, KnownLoad("sensor.car", "ev", "kW")], m=means(200.0))["2026-12-28"]
    assert x["kwh"] == {"ev": 6.0, "office": 4.8, gaps.NOT_SPLIT: pytest.approx(24 - 4.8)}
    assert sum(x["kwh"].values()) == pytest.approx(meter.kwh)
    assert sum(x["gbp"].values()) == pytest.approx(meter.pence / 100, abs=0.01)
    assert x["whole"] == ["ev", gaps.NOT_SPLIT, "office"]
    assert len(x["slots"]) == 48 and len(x["hours"]) == 24


def test_live_readings_are_kept_and_only_the_rest_is_filled(tmp_path):
    # Readings stop at 11:10, part way through a half hour.
    x = one(tmp_path, settled(kwh=0.6), timeline(tmp_path, until=134))["2026-12-28"]
    assert sorted(x["slots"]) == list(range(22, 48))
    assert x["kwh"]["cooking"] == pytest.approx(134 / 12, abs=1e-3)
    # In that half hour the live ten minutes used a sixth of a kWh; only what is left of the total is filled in.
    assert x["slots"][22] == {gaps.NOT_SPLIT: pytest.approx(0.6 - 1 / 6, abs=1e-3)}
    assert x["kwh"][gaps.NOT_SPLIT] == pytest.approx(25 * 0.6 + 0.6 - 1 / 6, abs=1e-3)
    assert "cooking" not in x["whole"]


def test_live_readings_never_make_a_half_hour_more_than_was_billed(tmp_path):
    x = one(tmp_path, settled(kwh=0.1), timeline(tmp_path, until=3))["2026-12-28"]
    assert sum(x["kwh"].values()) == pytest.approx(4.8)


def test_devices_never_take_more_than_was_used(tmp_path):
    x = one(tmp_path, settled(kwh=0.05), loads=[PLUG], m=means(5000.0))["2026-12-28"]
    assert x["kwh"] == {"office": pytest.approx(2.4)}


def test_a_device_with_missing_hours_is_not_known_all_day(tmp_path):
    x = one(tmp_path, settled(), loads=[PLUG], m=means(200.0, hours=range(12)))["2026-12-28"]
    assert x["kwh"]["office"] == pytest.approx(2.4) and "office" not in x["whole"]
    fridge = KnownLoad("sensor.plug", "fridge", offline_w=40.0)
    x = one(tmp_path, settled(), loads=[fridge])["2026-12-28"]
    assert x["kwh"]["fridge"] == pytest.approx(0.96) and "fridge" in x["whole"]


def test_a_timed_load_counts_only_if_there_is_room_for_it(tmp_path):
    floor = ScheduledLoad("Floor", 500, ["05:50-07:50"])
    x = one(tmp_path, settled(), scheduled=[floor])["2026-12-28"]
    assert x["kwh"]["heating"] == pytest.approx(1.0)
    assert one(tmp_path, settled(kwh=0.1), scheduled=[floor])["2026-12-28"]["kwh"].get("heating", 0) < 0.1
    overnight = ScheduledLoad("Heater", 500, ["23:00-01:00"])
    assert one(tmp_path, settled(), scheduled=[overnight])["2026-12-28"]["kwh"]["heating"] == pytest.approx(1.0)


def test_without_costs_the_tariff_prices_it_and_the_charger_says_what_the_car_took(tmp_path):
    x = one(tmp_path, settled(p=None), loads=[KnownLoad("sensor.plug", "ev")], m=means(100.0))["2026-12-28"]
    assert x["kwh"]["ev"] == pytest.approx(2.4)
    assert sum(x["gbp"].values()) == pytest.approx((12 * 0.5 * 6.6 + 36 * 0.5 * 35.85) / 100, abs=0.01)


def test_the_charger_is_used_until_octopus_has_worked_out_the_car(tmp_path):
    charger = KnownLoad("sensor.plug", "ev")
    x = one(tmp_path, settled(kwh=2.0), loads=[charger], m=means(3000.0, hours=range(2)))["2026-12-28"]
    assert x["kwh"]["ev"] == pytest.approx(6.0)
    x = one(tmp_path, settled(ev={0: 3.0}), loads=[charger], m=means(3000.0, hours=range(2)))["2026-12-28"]
    assert x["kwh"]["ev"] == pytest.approx(3.0)


def test_a_day_with_thin_readings_all_through_counts_as_recorded(tmp_path):
    filled = one(tmp_path, settled(kwh=0.5), timeline(tmp_path))
    assert filled["2026-12-28"]["slots"] == {}
    assert gaps.trend_days(filled) == [{"d": "2026-12-28", "kwh": {"cooking": 24.0}, "gbp": {"cooking": 4.8}}]


def test_recorded_days_and_days_before_the_record_are_left_alone(tmp_path):
    full = [Day("2026-12-28", samples=8500)]
    assert one(tmp_path, settled(), recorded=full) == {}
    assert one(tmp_path, settled(date(2026, 12, 1)), timeline(tmp_path)) == {}
    assert gaps.fill([settled()], [], None, [], [], {}, RATES) == {}


def test_clock_change_days_keep_all_their_energy(tmp_path):
    for d, n in ((date(2026, 10, 25), 50), (date(2027, 3, 28), 46)):
        meter = settled(d)
        x = one(tmp_path, meter, timeline(tmp_path, d, 0, first="2026-10-01"))[d.isoformat()]
        assert len(meter.rows) == n
        assert x["kwh"][gaps.NOT_SPLIT] == pytest.approx(n * 0.5)
        assert all(kwh == {gaps.NOT_SPLIT: 1.0} for kwh, _ in x["hours"].values())


def test_the_trend_puts_filled_days_and_hours_in_order_without_repeating_any(tmp_path):
    tl = timeline(tmp_path, until=134)
    for f in tmp_path.glob("*.json"):  # prices, which live hours need
        f.write_text(json.dumps(json.loads(f.read_text()) | {"price": [20.0] * 48}))
    filled = one(tmp_path, settled(), tl)
    days = [
        Day("2026-12-27", kwh={"cooking": 24.0}, samples=8600),
        Day("2026-12-29", kwh={"cooking": 1.0}, samples=8600),
    ]
    out = category_trend(days, tl, filled)
    assert [(x["d"][-2:], x.get("filled", False)) for x in out["days"]] == [("27", False), ("28", True), ("29", False)]
    hours = [x["d"] for x in out["hours"]]
    assert hours == sorted(set(hours)) and len(hours) == 48
    assert [x.get("filled", False) for x in out["hours"][-14:]] == [False] + [True] * 13


NOW = datetime(2026, 12, 28, 23, 40, tzinfo=UTC)


class CountingOctopus:
    def __init__(self, until):
        self.until, self.asked = until, []

    def telemetry(self, start, end):
        self.asked.append((start, end))
        n = max(0, int((min(end, self.until) - start).total_seconds() // 60))
        return [Sample(start + timedelta(minutes=i), 300.0) for i in range(n)]


def test_only_the_newest_readings_are_asked_for_while_there_are_none():
    start = NOW - timedelta(hours=12)
    quiet = CountingOctopus(until=start + timedelta(minutes=5))
    assert main.new_readings(quiet, start, NOW) == []
    assert quiet.asked == [(NOW - timedelta(hours=2), NOW)]
    back = CountingOctopus(until=NOW)
    got = main.new_readings(back, start, NOW)
    assert len(got) == 12 * 60 and [x.at for x in got] == sorted({x.at for x in got})
    usual = CountingOctopus(until=NOW)
    main.new_readings(usual, NOW - timedelta(minutes=20), NOW)
    assert len(usual.asked) == 1


def test_the_dashboard_is_told_when_the_meter_was_last_heard_from(tmp_path):
    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path)
    ledger = Ledger(tmp_path / "state.json", UTC)
    ledger.state.last_ts = "2026-12-28T11:15:10+00:00"
    web = mock.Mock()
    with mock.patch.object(main, "datetime", SimpleNamespace(now=lambda tz=None: NOW)):
        octo = CountingOctopus(until=NOW - timedelta(days=1))
        assert main.cycle(s, octo, None, ledger, None, RATES, main.Buffer(), web=web) is None
    web.put.assert_called_once_with("status", {"last_reading": "2026-12-28T11:25:10+00:00", "max_lag_minutes": 30})
    ledger.state.last_reading = "2026-12-28T11:25:10+00:00"
    ledger.save()
    assert Ledger(tmp_path / "state.json", UTC).state.last_reading == "2026-12-28T11:25:10+00:00"
