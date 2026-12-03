from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from wattson.ambient import Ambient
from wattson.analytics import insights, weather_model
from wattson.config import Tariff
from wattson.ledger import Day, Ledger
from wattson.models import Allocation
from wattson.tariff import Rates
from wattson.tempest import Reading, Weather

LONDON = ZoneInfo("Europe/London")


def day_of(d: date, temp: float, base_kwh=8.0, per_degree=1.5, ev=0.0, **kw) -> Day:
    deficit = max(0.0, 15.5 - temp)
    total = base_kwh + per_degree * deficit
    return Day(
        d.isoformat(),
        kwh={"always_on": 5.0, "background": total - 5.0, "ev": ev},
        pence={"always_on": 100.0, "background": 200.0, "ev": ev * 7},
        samples=8640,
        temp_sum=temp * 8640,
        temp_n=8640,
        deficit_sum=deficit * 8640,
        hourly_kwh=[(total + ev) / 24] * 24,
        **kw,
    )


def days(n=40):
    start = date(2026, 10, 1)
    return [day_of(start + timedelta(days=i), temp=2 + (i * 7) % 14, ev=10.0 if i % 3 == 0 else 0.0) for i in range(n)]


def test_weather_model_recovers_slope_and_ignores_car_charging():
    model = weather_model(days())
    assert model["kwh_per_degree"] == pytest.approx(1.5)
    assert model["base_kwh"] == pytest.approx(8.0)
    assert model["r2"] == pytest.approx(1.0)


def test_weather_model_needs_enough_varied_days():
    assert weather_model(days(5)) is None
    summer = [day_of(date(2026, 7, 1) + timedelta(days=i), temp=20) for i in range(20)]
    assert weather_model(summer) is None


def test_insights_compare_with_weather_and_typical_day():
    history = days()
    cold = day_of(date(2026, 11, 10), temp=0.5, base_kwh=8.0 * 1.2, per_degree=1.5 * 1.2)
    today = Day("2026-11-11", kwh={"background": 6.0})
    now = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
    out = insights(history + [cold], today, now, LONDON, 50.0, 200.0)
    assert out["yesterday_vs_weather"][0] == pytest.approx(20.0, abs=0.1)
    assert out["yesterday_vs_weather"][1]["mean_temperature"] == 0.5
    avg = out["average_daily_cost"]
    assert avg[1]["days"] == 30
    assert sum(avg[1]["share_30d"].values()) == pytest.approx(100, abs=0.5)
    assert len(avg[1]["hourly_profile_kwh"]) == 24
    typical = out["energy_today_vs_typical"][1]["typical_by_now_kwh"]
    assert out["energy_today_vs_typical"][0] == pytest.approx(100 * (6 - typical) / typical, abs=0.1)
    assert out["always_on_annual_cost"][0] > 0


def test_insights_with_no_history_still_describe_today():
    out = insights([], Day("2026-11-11"), datetime(2026, 11, 11, 12, tzinfo=UTC), UTC, 50.0, None)
    assert out["weather_sensitivity"][0] is None
    assert "average_daily_cost" not in out
    assert out["daylight_hours_today"][0] is None


def test_ledger_records_weather_daylight_and_darkness(tmp_path):
    ledger = Ledger(tmp_path / "state.json", LONDON)
    t0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)  # sunset in London is about 15:53
    weather = Weather([Reading(t0 + timedelta(minutes=i), 5.0 + i / 60, 1000.0) for i in range(121)])
    amb = Ambient(LONDON, 51.5, -0.13, weather)
    allocs = [Allocation(t0 + timedelta(seconds=10 * i), 1000, {"background": 1000}) for i in range(720)]
    ledger.add(allocs, [], Rates(Tariff(), LONDON), amb)
    d = ledger.state.today
    assert d.samples == 720
    assert d.temp_min == 5.0 and d.temp_max == pytest.approx(7.0, abs=0.02)
    assert d.degree_days == pytest.approx(15.5 - 6.0, abs=0.05)
    assert d.sunset.startswith("2026-12-01T15:5")
    assert d.dark_hours == pytest.approx(65 / 60, abs=0.05)  # 15:55 to 17:00
    assert d.dark_kwh == pytest.approx(d.dark_hours, abs=0.01)
    assert d.hourly_kwh[15] == pytest.approx(1.0) and d.hourly_kwh[16] == pytest.approx(1.0)


def test_ledger_counts_lights_and_evening_switch_on(tmp_path):
    ledger = Ledger(tmp_path / "state.json", UTC)
    weather = Weather([Reading(datetime(2026, 12, 1, 16, 0, tzinfo=UTC), 5.0, 40.0)])
    amb = Ambient(UTC, weather=weather)
    t = datetime(2026, 12, 1, 16, 10, tzinfo=UTC)
    on = {"light.lamp": [(t, t + timedelta(hours=1))], "light.porch": [(t - timedelta(hours=8), t)]}
    cats = {"light.lamp": "lighting", "light.porch": "lighting"}
    ledger.add_switches(on, {"light.lamp": 60.0}, cats, t - timedelta(hours=1), t + timedelta(minutes=30), amb)
    ledger.add_switches(on, {"light.lamp": 60.0}, cats, t + timedelta(minutes=30), t + timedelta(hours=2), amb)
    lamp = ledger.state.today.switches["light.lamp"]
    assert lamp == {"on_minutes": 60.0, "kwh": 0.06, "starts": 1}
    assert ledger.state.today.switches["light.porch"]["starts"] == 0  # switched on before the window
    assert ledger.state.today.evening_lights_on == t.isoformat()
    assert ledger.state.today.evening_lights_lux == 40.0


def test_finished_days_go_to_history(tmp_path):
    ledger = Ledger(tmp_path / "state.json", UTC)
    rates = Rates(Tariff(), UTC)
    for i in range(4):
        t = datetime(2026, 12, 1 + i, 12, tzinfo=UTC)
        ledger.add([Allocation(t, 500, {"always_on": 500})], [], rates)
    ledger.save()
    again = Ledger(tmp_path / "state.json", UTC)
    assert [d.day for d in again.completed_days()] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert again.history[0] == asdict(ledger.completed_days()[0])


def hourly(d: date, hours: list[float], kwh: float = 24.0, samples: int = 8640) -> Day:
    return Day(d.isoformat(), kwh={"background": kwh}, pence={"background": 500.0}, samples=samples, hourly_kwh=hours)


def test_typical_day_leaves_out_days_without_a_whole_hourly_profile():
    before = hourly(date(2026, 12, 3), [0.0] * 24)  # recorded before the profile existed
    upgraded = hourly(date(2026, 12, 4), [0.0] * 18 + [1.0] * 6)
    whole = hourly(date(2026, 12, 5), [1.0] * 24)
    today = hourly(date(2026, 12, 6), [1.0] * 12 + [0.0] * 12, 12.0, 4320)
    noon = datetime(2026, 12, 6, 12, tzinfo=UTC)
    assert insights([before, upgraded, whole], today, noon, UTC, 50, 400)["energy_today_vs_typical"][0] == 0
    out = insights([before, upgraded], today, noon, UTC, 50, 400)
    assert "energy_today_vs_typical" not in out
    assert out["average_daily_cost"][1]["hourly_profile_kwh"] is None
