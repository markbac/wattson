import json
import random
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import httpx
import pytest

from wattson import appliances, forecast, outlook, views
from wattson.config import Appliance, House, Settings, SwitchedLoad, Tariff
from wattson.heating import HeatModel
from wattson.homeassistant import HomeAssistant
from wattson.house import GasForecast, bill_insights, gas_level, gas_model
from wattson.ledger import Day, Ledger
from wattson.meter import MeterDay
from wattson.models import Allocation, Sample
from wattson.octopus import HalfHour
from wattson.replay import relearn_lights
from wattson.tariff import Rates
from wattson.timeline import Timeline
from wattson.weather import Hour, OpenMeteo, daily_weather

HOUR = timedelta(hours=1)
FIRST = date(2025, 10, 1)
PRICES = forecast.Prices(house=0.30, car=0.07, gas=0.08, standing=0.70)


def daylight(d: date) -> float:
    return 12 - 4.5 * abs((d - date(d.year, 6, 21)).days - 91) / 91 if d.month in (1, 2, 11, 12) else 14.0


def season(d: date) -> float:
    """2 °C in January, 18 °C in July, with a wobble from day to day."""
    away = abs((d.timetuple().tm_yday - 196 + 182) % 365 - 182) / 182
    return 18 - 16 * away + (d.toordinal() * 7 % 9) - 4


def past(n=420):
    days = [FIRST + timedelta(days=i) for i in range(n)]
    temps = {d: [season(d)] * 24 for d in days}

    def gas_day(d):
        kwh = 18 + 10 * max(0.0, 13 - season(d))
        t = datetime.combine(d, time(), UTC)
        return MeterDay(d, [HalfHour(t + i * HOUR / 2, kwh / 48, kwh / 6) for i in range(48)], True)

    home = {d: 15 + 5 * (d.weekday() >= 5) + 0.5 * max(0.0, 15.5 - season(d)) for d in days}
    return days, temps, [gas_day(d) for d in days], home


def test_least_squares_recovers_coefficients_and_their_errors():
    rnd = random.Random(1)
    rows = [[1.0, rnd.uniform(0, 10), rnd.uniform(0, 5)] for _ in range(300)]
    ys = [3 + 2 * a - 1 * b + rnd.gauss(0, 0.5) for _, a, b in rows]
    coef, err = forecast.least_squares(rows, ys)
    assert coef == pytest.approx([3, 2, -1], abs=0.2)
    assert all(abs(c - t) < 4 * e for c, t, e in zip(coef, [3, 2, -1], err, strict=True))
    assert forecast.least_squares([[1.0, 2.0, 4.0]] * 50, [1.0] * 50) is None


def test_next_days_follow_the_forecast_then_normal_weather():
    days, temps, gas, home = past()
    today = days[-1] + timedelta(days=1)
    ahead = {today + timedelta(days=i): [3.0] * 24 for i in range(1, 8)}
    out = forecast.next_days(today, ahead, lambda d: [8.0, 12.0], gas, home, [10.0] * 56, temps, daylight, PRICES)
    assert len(out) == 14
    assert out[0]["forecast"] and not out[13]["forecast"]
    assert out[0]["gas"] == pytest.approx(118, abs=3) and out[13]["temp"] == 10.0
    assert out[13]["gas"] == pytest.approx(48, abs=3)
    for d in out:
        assert d["lo"] <= d["gbp"] <= d["hi"]
        assert d["gbp"] == pytest.approx(d["house_gbp"] + d["gas_gbp"] + d["car_gbp"] + d["standing_gbp"], abs=0.03)
    # With no normals the list stops where the forecast does.
    assert len(forecast.next_days(today, ahead, lambda d: [], gas, home, [], temps, daylight, PRICES)) == 7


def test_year_ahead_ranges_from_mild_to_cold():
    days, temps, gas, home = past()

    def normal(d):
        return [season(d) + (y - 7) * 0.5 for y in range(15)]

    out = forecast.year_ahead(days[-1], normal, gas, home, [10.0] * 56, temps, daylight, PRICES)
    assert len(out["months"]) == 12 and out["months"][0]["m"] == "2026-12"
    assert out["lo"] < out["gbp"] < out["hi"]
    assert out["gbp"] == pytest.approx(sum(m["gbp"] for m in out["months"]), abs=12)
    by_month = {m["m"][5:]: m for m in out["months"]}
    assert by_month["01"]["gas"] > 4 * by_month["07"]["gas"]
    assert forecast.year_ahead(days[-1], lambda d: [], gas, home, [], temps, daylight, PRICES) is None


def test_track_record_only_uses_what_came_before():
    _, temps, gas, home = past()
    out = forecast.track_record(gas, home, temps, daylight)
    assert out["gas"]["months_tested"] == 10 and out["gas"]["typical_miss_percent"] <= 2
    # A house that doubles its use in the last month can't have been predicted.
    last = set(sorted(home)[-28:])
    doubled = {d: k * (2 if d in last else 1) for d, k in home.items()}
    assert forecast.track_record(gas, doubled, temps, daylight)["house"]["latest_miss_percent"] == pytest.approx(
        -50, abs=3
    )


def test_gas_level_goes_halfway_to_recent_use():
    _, temps, gas, _ = past()
    model = gas_model(gas, temps)
    lower = [MeterDay(d.day, [HalfHour(r.at, r.kwh * 0.8) for r in d.rows], True) for d in gas[-28:]]
    assert gas_level(model, gas[:-28] + lower, temps) == pytest.approx(0.9, abs=0.01)


def test_wind_and_sun_effects_are_found_only_when_real():
    days, temps, gas, _ = past()
    rnd = random.Random(2)
    weather = {d: Hour(season(d), rnd.uniform(1, 9), rnd.uniform(10, 150)) for d in days}
    assert set(forecast.gas_drivers(gas, temps, weather)) == {"days"}

    def leaky(d: MeterDay) -> MeterDay:
        w, cold = weather[d.day], max(0.0, 13 - season(d.day))
        extra = (cold * (w.wind - 5) - 2 * w.sun * 24 / 1000) / 48 if cold > 1 else 0.0
        return MeterDay(d.day, [HalfHour(r.at, r.kwh + extra) for r in d.rows], True)

    out = forecast.gas_drivers([leaky(d) for d in gas], temps, weather)
    assert out["wind"]["kwh"] > 5 and out["wind"]["windy_mph"] > out["wind"]["usual_mph"]
    assert out["sun"]["kwh"] == pytest.approx(2 * 0.8 * 3.36, abs=1.5)


def test_weather_adjusted_change_sees_past_a_mild_spell():
    _, temps, gas, _ = past()
    assert forecast.weather_adjusted_change(gas, temps)["change"] == 0
    less = [MeterDay(d.day, [HalfHour(r.at, r.kwh * 0.75) for r in d.rows], True) for d in gas[-60:]]
    assert forecast.weather_adjusted_change(gas[:-60] + less, temps)["change"] == -25


def test_solar_is_used_first_and_the_rest_sold():
    t0 = datetime(2025, 12, 1, tzinfo=UTC)
    hours = [t0 + i * HOUR for i in range(365 * 24)]
    sun = {t: Hour(10, 3, 500.0 if 10 <= t.hour < 14 else 0.0) for t in hours}
    use = dict.fromkeys(hours, 1.0)
    out = {x["kwp"]: x for x in forecast.solar_savings(use, sun, lambda t: 30.0)}
    assert out[4]["made_kwh"] == pytest.approx(4 * 0.5 * 0.92 * 4 * 365, abs=2)
    assert out[4]["used_kwh"] == 4 * 365 and out[4]["saved_gbp"] == 438
    assert out[2]["exported_kwh"] == 0
    assert forecast.solar_savings(dict(list(use.items())[:2000]), sun, lambda t: 30.0) == []


# Weather service


class FakeMeteo:
    def __init__(self, now):
        self.now, self.calls = now, []

    def __call__(self, request):
        q = dict(request.url.params)
        self.calls.append((request.url.host, q))
        if "daily" in q:
            days = [date(2024, 1, 1) + timedelta(days=i) for i in range(731)]
            return httpx.Response(
                200, json={"daily": {"time": [d.isoformat() for d in days], "temperature_2m_mean": [5.0] * 731}}
            )
        if "forecast_days" in q:
            a = self.now - timedelta(days=7)
            times = [a + i * HOUR for i in range(23 * 24)]
        else:
            a = datetime.fromisoformat(q["start_date"])
            times = [a + i * HOUR for i in range(((datetime.fromisoformat(q["end_date"]) - a).days + 1) * 24)]
        n = len(times)
        temps = [10.0] * (n - 1) + [None]  # the last hour isn't known yet
        body = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times], "temperature_2m": temps}
        return httpx.Response(
            200,
            json={
                "hourly": body
                | {"wind_speed_10m": [3.0] * n, "shortwave_radiation": [0.0] * n, "wind_direction_10m": [200] * n}
            },
        )


def test_weather_service_rounds_the_position_and_matches_the_house(tmp_path):
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    fake = FakeMeteo(now)
    w = OpenMeteo(51.23456, -0.98765, tmp_path / "w.json", httpx.Client(transport=httpx.MockTransport(fake)))
    own = {now.replace(hour=0) - i * HOUR: 8.5 for i in range(500)}
    w.refresh(now, own)
    assert all((q["latitude"], q["longitude"]) == ("51.2", "-1.0") for _, q in fake.calls)
    assert w.bias == pytest.approx(-1.5)
    assert set(w.temperatures(w.ahead).values()) == {8.5}
    assert min(w.ahead) >= now > max(w.past)
    assert w.normal(date(2028, 2, 29)) == [3.5, 3.5]
    n = len(fake.calls)
    w.refresh(now + timedelta(minutes=30), own)
    assert len(fake.calls) == n  # not again so soon
    again = OpenMeteo(51.23456, -0.98765, tmp_path / "w.json", httpx.Client(transport=httpx.MockTransport(fake)))
    assert again.past == w.past and again.normals
    assert OpenMeteo(55.0, -3.0, tmp_path / "w.json").past == {}  # moved house


def test_weather_service_is_off_unless_asked_for(tmp_path):
    assert House().weather_service is None
    with pytest.raises(SystemExit):
        House(weather_service="other")


# Appliances


def at(h, m=0):
    return datetime(2026, 12, 1, h, m, tzinfo=UTC)


def test_runs_survive_dropping_offline_and_ignore_short_spins():
    states = [(at(9), "stop"), (at(10), "run"), (at(10, 20), "unavailable"), (at(10, 25), "run"), (at(11), "stop")]
    states += [(at(12), "run"), (at(12, 5), "stop"), (at(13), "run")]
    assert appliances.runs(states) == [(at(10), at(11))]


def test_each_run_has_its_energy_water_cost_and_a_ceiling_from_the_meter(tmp_path):
    rates = Rates(Tariff(), UTC)
    tl = Timeline(tmp_path / "days", UTC)

    def power(i):
        t = at(8) + timedelta(seconds=10 * i)
        return {
            "always_on": 300.0,
            "background": 1000.0 if at(10) <= t < at(11) else 0.0,
            "ev": 7000.0 if t.hour == 10 else 0.0,
        }

    tl.add(
        [Allocation(at(8) + timedelta(seconds=10 * i), sum(power(i).values()), power(i)) for i in range(5 * 360)],
        rates,
        [],
    )
    a = Appliance("sensor.e", "sensor.w", "sensor.s")
    history = {
        "sensor.s": [(at(9), "stop"), (at(10), "run"), (at(11), "stop")],
        "sensor.e": [(at(9), "10.0"), (at(9, 30), "unavailable"), (at(11, 10), "10.8")],
        "sensor.w": [(at(9), "500"), (at(10, 30), "540.5")],
    }
    log = appliances.ApplianceLog(tmp_path / "a.json")
    for _ in range(2):  # seeing it again doesn't count it twice
        log.update("Washer", a, history, rates, tl)
    log.save()
    (run,) = appliances.ApplianceLog(tmp_path / "a.json").runs["Washer"].values()
    assert (run["kwh"], run["litres"], run["pence"]) == (0.8, 40.5, 35.85)
    assert run["meter_kwh"] == pytest.approx(1.0, abs=0.01)  # the car isn't blamed on the washer
    s = appliances.summary(log.runs["Washer"], at(20))
    assert s["runs_30d"] == 1 and s["cost_gbp"] == 0.29 and s["most_by_meter_kwh"] == run["meter_kwh"]


def test_months_leave_out_resets_and_catching_up():
    kwh = {at(1): 0.5, at(2): -275.0, at(3): 275.0, at(4): 0.7}
    assert appliances.monthly(kwh, {at(1): 40.0, at(3): 7934.0}, UTC) == [{"m": "2026-12", "kwh": 1.2, "litres": 40}]


def test_appliances_can_be_a_sensor_or_have_details():
    h = House(appliances={"A": "sensor.a", "B": {"energy": "sensor.b", "state": "sensor.s"}})
    assert h.appliances == {"A": Appliance("sensor.a"), "B": Appliance("sensor.b", None, "sensor.s")}


# Lights


def test_light_costs_use_the_best_wattage_known_now():
    days = [
        Day(
            "2026-12-01",
            switches={"light.a": {"on_minutes": 600.0, "kwh": 0.0, "starts": 2}, "light.gone": {"on_minutes": 60.0}},
        )
    ]
    known = {
        "light.a": {"name": "Lamp", "watts": 20.0, "source": "learned"},
        "light.b": {"name": "Off", "watts": 9.0, "source": "assumed"},
    }
    (x,) = views.lights(days, known, 35.0)
    assert (x["name"], x["hours_per_day"], x["kwh"]) == ("Lamp", 10.0, 0.2)
    assert x["gbp_per_year"] == pytest.approx(0.2 * 365 * 0.35, abs=0.01)


def test_switched_sockets_are_not_listed_as_lights():
    days = [
        Day("2026-12-01", switches={e: {"on_minutes": 120.0} for e in ("light.a", "switch.strip_1", "media_player.tv")})
    ]
    known = {
        "light.a": {"name": "Lamp", "watts": 20.0, "source": "learned"},
        "switch.strip_1": {"name": "Strip socket", "watts": 9.0, "source": "assumed", "plug": "Bar 1"},
        "media_player.tv": {"name": "TV", "watts": 90.0, "source": "learned", "signal": True},
    }
    assert sorted(x["entity"] for x in views.lights(days, known, 35.0)) == ["light.a", "media_player.tv"]


def test_lights_are_relearned_from_saved_readings(tmp_path):
    spans = [(at(h), at(h, 30)) for h in range(8, 12)]
    samples = [
        Sample(t, 300 + 40 * any(a <= t < b for a, b in spans))
        for t in (at(0) + timedelta(seconds=10 * i) for i in range(8640))
    ]

    class HA:
        def switched_entities(self, loads):
            return {"light.a": loads[0]}

        def on_off_history(self, ids, start, end):
            return {"light.a": [(start, False), *((t, on) for a, b in spans for t, on in ((a, True), (b, False)))]}

    s = SimpleNamespace(state_dir=tmp_path, switched_loads=[SwitchedLoad("light.*")])
    ledger = Ledger(tmp_path / "state.json", UTC)
    ledger.history = [asdict(Day("2026-12-01"))]
    ledger.save_history()
    assert relearn_lights(s, samples, HA(), UTC) == (8, 1)
    assert relearn_lights(s, samples, HA(), UTC) == (0, 0)
    again = Ledger(tmp_path / "state.json", UTC)
    assert again.history[0]["switches"]["light.a"]["on_minutes"] == 120
    assert all(abs(o["w"]) == 40 for o in again.state.light_steps)


# Price now


def test_price_now_says_when_it_changes():
    rates = Rates(Tariff(), UTC)
    out = outlook.price_now(rates, [], at(20, 10))
    assert out["price_now"][0] == 35.85 and out["cheap_now"][0] == "OFF"
    assert out["cheap_now"][1]["next_cheap_from"].startswith("2026-12-01T23:30")
    night = outlook.price_now(rates, [], at(23, 45))
    assert night["cheap_now"][0] == "ON" and night["price_now"][1]["until"].startswith("2026-12-02T05:30")
    slot = (at(21), at(22))
    assert outlook.price_now(rates, [slot], at(20, 10))["cheap_now"][1]["next_cheap_from"].startswith(
        "2026-12-01T21:00"
    )


def test_planned_slots_are_listed_apart_from_running_ones():
    now = at(20)
    attrs = {"planned_dispatches": [{"start": at(h).isoformat(), "end": at(h + 1).isoformat()} for h in (20, 22)]}
    states = [
        {"entity_id": "binary_sensor.octopus_energy_x_intelligent_dispatching", "state": "on", "attributes": attrs}
    ]
    ha = HomeAssistant(
        "http://ha", "t", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=states)))
    )
    planned = []
    assert ha.dispatches(House().dispatching, now, planned) == [(at(20), at(21))]
    assert planned == [(at(22), at(23))]


def test_everything_together_is_plain_data(tmp_path):
    """The whole hourly step with a year of data and the weather service on."""
    from wattson.config import KnownLoad
    from wattson.hastats import HAStats
    from wattson.house import HouseInsights
    from wattson.meter import MeterStore

    days, temps, gas, _ = past()
    s = Settings(
        "k", "A", "http://ha", "t", "m", timezone="UTC", state_dir=tmp_path,
        known_loads=[KnownLoad("sensor.ev", "ev", "kW")],
        house=House("sensor.out", weather_service="open-meteo", appliances={"Washer": "sensor.e"}),
    )  # fmt: skip
    stats = HAStats("http://ha", "t", httpx.Client())
    hours = [datetime.combine(d, time(h), UTC) for d in days for h in range(24)]
    stats.means = {
        "sensor.out": {t: season(t.date()) for t in hours},
        "sensor.ev": {t: 7.0 * (t.hour < 2) for t in hours},
    }
    meter = MeterStore(tmp_path / "meter.json", UTC)
    for d in gas:
        for r in d.rows:
            ev = 3.5 if r.at.hour < 2 else 0.0
            kwh = 0.4 + 0.1 * (d.day.weekday() >= 5) + ev
            split = d.day > days[-100]  # costs only lately, as Octopus gives them
            meter.rows["gas"][r.at] = HalfHour(r.at, r.kwh, r.pence, 0.6)
            p = 6.6 if r.at.hour < 5 else 35.85
            meter.rows["electricity"][r.at] = (
                HalfHour(r.at, kwh, kwh * p, 0.9, ev, ev * p) if split else HalfHour(r.at, kwh)
            )
    now = datetime.combine(days[-1] + timedelta(days=1), time(12), UTC)
    h = HouseInsights(s, meter, stats, Rates(Tariff(), UTC), 51.5, -0.1)
    h.weather._client = httpx.Client(transport=httpx.MockTransport(FakeMeteo(now)))
    h.weather.refresh(now, stats.means["sensor.out"])
    home, car = h.split_days()
    assert (
        len(home) == len(days) and car[days[0]] == pytest.approx(14.0) and home[days[5]] == pytest.approx(19.2, abs=5)
    )
    ins = h.insights([], now)
    usual = outlook.prices(h).gas
    states = [
        {
            "entity_id": "sensor.octopus_energy_gas_1_2_current_rate",
            "state": "0.25",
            "attributes": {"tariff": "G-1R-OE-FIX-18M-26-12-16-G"},
        }
    ]
    h.ha = HomeAssistant(
        "http://ha", "t", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=states)))
    )
    h.refresh_gas_price()
    assert usual != 0.25 and outlook.prices(h).gas == pytest.approx(0.25)
    states[0]["attributes"]["tariff"] = "G-1R-VAR-22-11-01-G"
    h.refresh_gas_price()
    assert outlook.prices(h).gas == pytest.approx(usual)
    more, picture = outlook.build(h, now)
    assert {"forecast_tomorrow", "forecast_7_days"} <= set(more)
    assert len(picture["days"]) == 14 and picture["solar"]
    out = views.history(h, ins | more, [], now, picture, {})
    json.dumps(out, allow_nan=False)
    assert out["days"][0]["e"]["ev_est"] == pytest.approx(14.0) and "ev" not in out["days"][0]["e"]
    assert "forecast" in {f["tab"] for f in out["findings"]}
    assert all("None" not in f["text"] and "nan" not in f["text"] for f in out["findings"])


# Heating, by wind speed


def blown(seed=3, direction=False):
    """A year of gas that really does follow the cold, the wind speed, the sunshine and the day before."""
    days, temps, _, home = past()
    rnd = random.Random(seed)
    weather = {
        d: Hour(season(d), rnd.uniform(1, 10), rnd.uniform(10, 150), rnd.choice([0.0, 90.0, 180.0, 270.0]))
        for d in days
    }
    gas = []
    for d in days:
        cold, w = max(0.0, 13 - season(d)), weather[d]
        before = max(0.0, 13 - season(d - timedelta(days=1))) if d > days[0] else cold
        kwh = 20 + 9 * cold + 0.8 * cold * w.wind - 3 * w.sun * 0.024 * min(1, cold / 3) + 2 * (before - cold)
        kwh += 25 * (direction and w.dir == 90 and cold > 1) + rnd.gauss(0, 3)
        t = datetime.combine(d, time(), UTC)
        gas.append(MeterDay(d, [HalfHour(t + i * HOUR / 2, max(0.0, kwh) / 48, kwh / 6) for i in range(48)], True))
    return days, temps, gas, home, weather


def test_heating_learns_from_the_wind_speed_itself():
    _, temps, gas, _, weather = blown()
    m = HeatModel.fit(gas[-365:], temps, weather, 13.0)
    assert (m.cold, m.wind, m.sun, m.before) == pytest.approx((9, 0.8, -3, 2), abs=0.5)
    # Twice the wind speed costs twice as much extra: there is no windy or calm.
    d = next(d for d in weather if season(d) < 4)
    extra = [m.parts(d, temps, weather | {d: Hour(3, v, 50)})["wind"] for v in (0, 4, 8)]
    assert extra[0] == 0 and extra[2] == pytest.approx(2 * extra[1]) and extra[1] > 20


def test_temperature_alone_is_used_when_the_wind_makes_no_difference():
    days, temps, gas, _ = past()
    rnd = random.Random(4)
    weather = {d: Hour(season(d), rnd.uniform(1, 9), rnd.uniform(10, 150)) for d in days}
    gas = [MeterDay(d.day, [HalfHour(r.at, r.kwh * rnd.uniform(0.9, 1.1)) for r in d.rows], True) for d in gas]
    assert HeatModel.fit(gas, temps, weather, 13.0) is None
    assert HeatModel.fit(gas[:40], temps, weather, 13.0) is None
    g = GasForecast(gas, temps, weather)
    assert g.expect(days[-1], temps, weather) == GasForecast(gas, temps).expect(days[-1], temps)
    assert forecast.heating_costs(gas, temps, weather, 0.08) is None


def test_each_coming_day_uses_its_own_wind_speed():
    days, temps, gas, home, weather = blown()
    today = days[-1] + timedelta(days=1)
    coming = [today + timedelta(days=i) for i in range(15)]
    ahead = {d: [3.0] * 24 for d in coming}
    winds = {d: Hour(3.0, float(i % 10), 0.0, 270.0) for i, d in enumerate(coming)}

    def run(ws):
        return forecast.next_days(
            today, ahead, lambda d: [], gas, home, [], temps, daylight, PRICES, weather | ws
        )  # fmt: skip

    out = run(winds)
    assert out[7]["gas"] > out[2]["gas"] + 30  # 8 m/s against 3, at the same temperature
    assert out[0]["mph"] == pytest.approx(2.2, abs=0.05) and out[0]["from"] == 270
    for d in out:
        x = d["heat"]
        assert x["gbp"] == pytest.approx(x["cold"] + x["wind"] + x["sun"], abs=0.02)
        assert 0 <= x["lo"] <= x["gbp"] <= x["hi"] and x["gbp"] < d["gas_gbp"]
    # Days the weather service doesn't reach go by temperature.
    short = run({d: w for d, w in winds.items() if d < coming[5]})
    assert "heat" in short[3] and "heat" not in short[4] and short[4]["gas"] > 0


def test_cost_by_wind_speed_rises_with_speed_and_cold():
    _, temps, gas, _, weather = blown()
    by = forecast.heating_costs(gas, temps, weather, 0.10)["by_speed"]
    assert by["mph"] == list(range(24))  # up to the windiest day seen, 10 m/s
    lines = {x["t"]: x["gbp"] for x in by["lines"]}
    assert set(lines) == {0, 4, 8, 12}  # nothing colder than it has seen, or too warm to need heating
    assert lines[0][0] == pytest.approx(13 * 9 * 0.10, rel=0.06)
    assert lines[0][20] - lines[0][0] == pytest.approx(0.8 * 20 / 2.237 * 13 * 0.10, rel=0.1)
    assert all(a < b for line in lines.values() for a, b in zip(line, line[1:], strict=False))
    assert all(lines[0][v] > lines[8][v] for v in by["mph"])


def test_direction_is_only_called_clear_when_it_is():
    for real in (True, False):
        _, temps, gas, _, weather = blown(direction=real)
        ways = {x["from"]: x for x in forecast.heating_costs(gas, temps, weather, 0.10)["directions"]}
        assert set(ways) == {"N", "E", "S", "W"}
        assert ways["E"]["clear"] is real and (ways["E"]["extra_kwh"] > 10) is real


def test_track_record_shows_what_the_wind_adds():
    _, temps, gas, home, weather = blown()
    out = forecast.track_record(gas, home, temps, daylight, weather)
    assert out["gas"]["typical_daily_miss_kwh"] < 0.6 * out["gas_by_temperature"]["typical_daily_miss_kwh"]
    assert "gas_by_temperature" not in forecast.track_record(gas, home, temps, daylight)


def test_the_bill_follows_the_forecast_wind():
    days, temps, gas, _, weather = blown()
    today = date(2026, 11, 20)
    settled = [d for d in gas if d.day < today]
    known = {d: t for d, t in temps.items() if d < today}
    ahead = {date(2026, 11, d): 3.0 for d in range(20, 31)}

    def bill(wind):
        ws = {d: w for d, w in weather.items() if d < today} | {d: Hour(3, wind, 0) for d in ahead}
        got = bill_insights(settled, settled, known, ahead, Rates(Tariff(), UTC), today, 1, 10.0, ws)
        return got["projected_bill"][1]["gas"]["still_to_come_gbp"]

    assert bill(9.0) - bill(1.0) == pytest.approx(11 * 0.8 * 8 * 10 * 0.10, rel=0.15)


def test_daily_direction_follows_the_stronger_winds_and_wraps_round_north():
    t0 = datetime(2026, 1, 5, tzinfo=UTC)
    hours = {t0 + i * HOUR: Hour(5, 6.0, 0, 350.0 if i % 2 else 10.0) for i in range(24)}
    d = daily_weather(hours, UTC)[t0.date()]
    assert min(d.dir, 360 - d.dir) < 1 and d.wind == 6
    hours = {t0 + i * HOUR: Hour(5, 9.0 if i % 2 else 1.0, 0, 270.0 if i % 2 else 90.0) for i in range(24)}
    assert daily_weather(hours, UTC)[t0.date()].dir == pytest.approx(270)
    assert daily_weather({t: Hour(5, 6, 0) for t in hours}, UTC)[t0.date()].dir is None


def test_wind_direction_is_added_to_weather_saved_without_it(tmp_path):
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    path = tmp_path / "w.json"
    fake = FakeMeteo(now)
    client = httpx.Client(transport=httpx.MockTransport(fake))
    OpenMeteo(51.2, -1.0, path, client).refresh(now, {})
    raw = json.loads(path.read_text())
    assert all(len(x) == 4 for x in raw["past"]) and set(raw["dirs"]) == {200}  # older versions read "past" alone
    del raw["dirs"]
    path.write_text(json.dumps(raw))
    old = OpenMeteo(51.2, -1.0, path, client)
    assert old.past and all(h.dir is None for h in old.past.values())
    old.refresh(now + timedelta(hours=13), {})
    assert sum(h.dir is None for h in old.past.values()) == 0
    # After that only the newest days are asked for.
    OpenMeteo(51.2, -1.0, path, client).refresh(now + timedelta(hours=26), {})
    starts = [
        q["start_date"] for _, q in fake.calls if "wind_direction_10m" in q.get("hourly", "") and "start_date" in q
    ]
    assert starts[0][:4] == starts[1][:4] == "2025" and starts[2] > "2026-11"
