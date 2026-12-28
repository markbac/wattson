import json
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from wattson import house
from wattson.config import House, Settings, Tariff
from wattson.hastats import HAStats
from wattson.homeassistant import HomeAssistant
from wattson.ledger import Ledger
from wattson.meter import MeterDay, MeterStore
from wattson.models import Allocation
from wattson.octopus import HalfHour, Octopus
from wattson.tariff import Rates

LONDON = ZoneInfo("Europe/London")
HALF = timedelta(minutes=30)
HOUR = timedelta(hours=1)


def meter_day(
    d: date, kwh: float = 24.0, p: float = 10.0, standing: float = 48.0, low: float | None = None
) -> MeterDay:
    start = datetime.combine(d, time(), UTC)
    each = [kwh / 48] * 48
    if low is not None:
        each[:4] = [low / 2000] * 4
    rows = [HalfHour(start + i * HALF, k, k * p, standing / 48) for i, k in enumerate(each)]
    return MeterDay(d, rows, True)


def temp_on(i: int) -> float:
    return float((i * 7) % 20)  # 0 to 19 °C


def winter(n=60, base=18.0, slope=10.0, balance=13.0):
    days = [date(2026, 10, 1) + timedelta(days=i) for i in range(n)]
    temps = {d: [temp_on(i)] * 24 for i, d in enumerate(days)}
    gas = [meter_day(d, base + slope * max(0.0, balance - temp_on(i)), p=8.0) for i, d in enumerate(days)]
    return gas, temps


def test_gas_model_finds_hot_water_heating_and_when_heating_starts():
    gas, temps = winter()
    model = house.gas_model(gas, temps)
    assert model["balance"] == 13.0
    assert model["base"] == pytest.approx(18.0)
    assert model["slope"] == pytest.approx(10.0)
    assert house.gas_model(gas[:10], temps) is None


def test_gas_day_is_judged_against_its_weather():
    gas, temps = winter()
    d = gas[-1].day + timedelta(days=1)
    temps[d] = [3.0] * 24  # 118 kWh expected
    out = house.gas_insights([*gas, meter_day(d, 118 * 1.5, p=8.0)], temps, 0.85)
    state, attrs = out["gas_vs_weather"]
    assert state == pytest.approx(50.0, abs=0.1)
    assert attrs["unusual"] is True
    assert "thermostat_saving" not in out  # that needs every season
    gas, temps = winter(365)
    # 13 of every 20 days are below 13 °C, but the mildest need less than a degree day's worth.
    out = house.gas_insights(gas, temps, 0.85)
    assert out["thermostat_saving"][1]["heating_days_per_year"] == pytest.approx(365 * 12 / 20, abs=3)
    assert out["thermostat_saving"][0] == pytest.approx(10 * 219 * 0.08, abs=4)


def test_room_cooling_and_warming_rates():
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    room, outdoor, gas, temp = {}, {}, {}, 20.0
    for i in range(600):
        t = t0 + i * HOUR
        heating = i % 12 == 0
        room[t], outdoor[t], gas[t] = temp, 5.0, 15.0 if heating else 0.0
        temp += 1.5 if heating else -0.01 * (temp - 5.0)
    out = house.room_warmth(room, outdoor, gas)
    assert out["hours_to_lose_1c"] == pytest.approx(1 / (0.01 * 12), abs=0.1)
    assert out["hours_to_gain_1c"] == pytest.approx(1 / 1.5, abs=0.1)
    # Warming doesn't need the outdoor temperature.
    assert house.room_warmth(room, {}, gas)["hours_to_gain_1c"] == out["hours_to_gain_1c"]


def test_base_load_alert_needs_a_lasting_rise():
    start = date(2026, 10, 1)

    def days(lows):
        return [meter_day(start + timedelta(days=i), low=w) for i, w in enumerate(lows)]

    up = house.base_load_insights(days([300] * 28 + [400] * 7), 30.0)
    assert up["base_load_change"][0] == 100
    assert up["base_load_change"][1]["cost_per_year_gbp"] == 263
    assert up["base_load_rising"][0] == "ON"
    assert house.base_load_insights(days([300] * 32 + [400] * 3), 30.0)["base_load_rising"][0] == "OFF"


def test_car_charge_is_one_session_across_pauses():
    t = datetime(2026, 12, 1, 23, tzinfo=UTC)
    rows = [HalfHour(t + i * HALF, 4.0, 26.4, 1.0, 3.5, 23.1) for i in (0, 1, 4, 5)]
    rows.append(HalfHour(t + timedelta(days=1), 4.0, 26.4, 1.0, 3.5, 23.1))
    state, attrs = house.car_insights(rows, t + timedelta(days=2), LONDON)["last_car_charge"]
    assert state == 0.23
    assert attrs["uses_30d"] == 2
    assert attrs["cost_30d_gbp"] == pytest.approx(5 * 0.231, abs=0.01)
    assert attrs["pence_per_kwh"] == 6.6


def test_full_price_use_leaves_out_the_car_and_cheap_hours():
    t = datetime(2026, 12, 1, tzinfo=UTC)
    rows = [HalfHour(t + i * HALF, 1.0, 6.6 if i < 12 else 35.85, 1.0) for i in range(47)]
    rows.append(HalfHour(t + 47 * HALF, 4.0, 4 * 6.6, 1.0, 3.5, 3.5 * 6.6))
    state, attrs = house.full_price_insights([MeterDay(t.date(), rows, True)], [], Rates(Tariff(), UTC))[
        "full_price_cost"
    ]
    assert attrs["kwh"] == 35.0
    assert state == pytest.approx(35 * 0.3585, abs=0.01)


def test_appliance_cost_ignores_counter_resets():
    t = datetime(2026, 12, 1, 12, tzinfo=UTC)
    changes = {t: 0.5, t + HOUR: 0.5, t + 10 * HOUR: -74.5, t + 12 * HOUR: 74.5}
    state, attrs = house.appliance_insight(changes, {}, Rates(Tariff(), UTC), t + timedelta(days=1))
    assert attrs["uses_30d"] == 1 and attrs["kwh"] == 1.0
    assert state == 0.36
    assert attrs["saving_if_overnight_30d_gbp"] == pytest.approx(0.29)


def test_bill_period_wraps_months():
    assert house.bill_period(date(2026, 12, 3), 1) == (date(2026, 12, 1), date(2027, 1, 1))
    assert house.bill_period(date(2027, 1, 3), 15) == (date(2026, 12, 15), date(2027, 1, 15))
    assert house.bill_period(date(2027, 2, 28), 28) == (date(2027, 2, 28), date(2027, 3, 28))


def test_projected_bill_uses_settled_days_then_the_forecast():
    gas, temps = winter(60)  # to 29 November
    for i in range(2):
        d = date(2026, 11, 30) + timedelta(days=i)
        temps[d] = [8.0] * 24
        gas.append(meter_day(d, 18 + 50, p=8.0))
    elec = [meter_day(d.day, 20.0, p=30.0) for d in gas]
    forecast = {date(2026, 12, 2) + timedelta(days=i): 3.0 for i in range(30)}
    state, attrs = house.bill_insights(elec, gas, temps, forecast, Rates(Tariff(), UTC), date(2026, 12, 2), 1)[
        "projected_bill"
    ]
    standing = 2 * 31 * 0.48
    assert state == pytest.approx(31 * 6.0 + 68 * 0.08 + 30 * 118 * 0.08 + standing, abs=0.5)
    assert attrs["days_settled"] == 1 and attrs["weather_adjusted"]
    assert attrs["previous_bill_gbp"] == pytest.approx(
        sum((d.pence + d.standing) / 100 for d in gas + elec if d.day.month == 11), abs=0.01
    )


def test_carbon_adds_both_fuels_and_ranks_hours():
    d = date(2026, 12, 1)
    t = datetime(2026, 12, 1, tzinfo=UTC)
    intensity = {t + i * HOUR: 100.0 if i == 3 else 200.0 for i in range(24)}
    out = house.carbon_insights([meter_day(d, 24.0)], [meter_day(d, 100.0)], intensity, UTC)
    assert out["cleanest_hour"][0] == "03:00"
    assert out["carbon_footprint"][1]["gas_kg"] == 18
    assert out["carbon_footprint"][0] == pytest.approx(4.7 + 18.3, abs=0.1)


# Costs that follow the price


def test_smart_charging_slots_make_the_whole_half_hour_cheap():
    rates = Rates(Tariff(), UTC)
    t = datetime(2026, 12, 1, 19, 10, tzinfo=UTC)
    rates.set_dispatches([(t, t + timedelta(minutes=30))])
    assert rates.pence(t - timedelta(minutes=5)) == 6.6 and rates.pence(t + timedelta(minutes=45)) == 6.6
    assert rates.pence(t + timedelta(minutes=50)) == 35.85
    rates.billed = {datetime(2026, 12, 1, 19, tzinfo=UTC): 12.0}
    assert rates.pence(t) == 12.0


def test_costs_are_corrected_when_the_price_changes(tmp_path):
    ledger, rates = Ledger(tmp_path / "state.json", UTC), Rates(Tariff(), UTC)
    t = datetime(2026, 12, 1, 19, tzinfo=UTC)
    ledger.add(
        [Allocation(t + timedelta(seconds=10 * i), 7300, {"ev": 7000, "always_on": 300}) for i in range(180)], [], rates
    )
    day = ledger.state.today
    assert day.pence["ev"] == pytest.approx(3.5 * 35.85) and day.ev_peak_kwh == pytest.approx(3.5)
    ledger.save()
    ledger = Ledger(tmp_path / "state.json", UTC)
    rates.set_dispatches([(t, t + HALF)])
    for _ in range(2):  # repeating it changes nothing
        ledger.reprice(rates)
        day = ledger.state.today
        assert day.pence == {"ev": pytest.approx(3.5 * 6.6), "always_on": pytest.approx(0.15 * 6.6)}
        assert day.ev_peak_kwh == pytest.approx(0) and day.peak_kwh["always_on"] == pytest.approx(0)


def test_planned_dispatches_count_only_while_running():
    now = datetime(2026, 12, 1, 20, tzinfo=UTC)

    def slot(h):
        return {"start": (now + h * HOUR).isoformat(), "end": (now + (h + 1) * HOUR).isoformat()}

    attrs = {"completed_dispatches": [slot(-5)], "planned_dispatches": [slot(0), slot(3)]}
    states = [
        {"entity_id": "binary_sensor.octopus_energy_x_intelligent_dispatching", "state": "on", "attributes": attrs},
        {"entity_id": "binary_sensor.other", "state": "on", "attributes": {}},
    ]
    ha = HomeAssistant(
        "http://ha", "t", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=states)))
    )
    assert [a for a, _ in ha.dispatches(House().dispatching, now)] == [now - 5 * HOUR, now]


# Fetching


def node(t, kwh, stats):
    return {"node": {"value": str(kwh), "startAt": t.isoformat(), "metaData": {"statistics": stats}}}


def cost(label, pence, kwh=None, kind="CONSUMPTION_COST"):
    return {"label": label, "type": kind, "value": kwh, "costInclTax": {"estimatedAmount": str(pence)}}


def test_half_hours_split_the_car_out_and_follow_pages():
    t = datetime(2026, 12, 1, 19, tzinfo=UTC)
    first = node(
        t,
        0.788,
        [
            cost("Home Low Rate", 4.37, "0.6619"),
            cost("EV Low Rate", 0.83, "0.1261"),
            cost("S", 0.93, None, "STANDING_CHARGE_COST"),
        ],
    )
    pages = [([first], True), ([node(t + HALF, 1, [])], False)]
    cursors = []

    def reply(request):
        body = json.loads(request.content)
        if "obtainKrakenToken" in body["query"]:
            return httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "x"}}})
        cursors.append(body["variables"]["c"])
        edges, more = pages[len(cursors) - 1]
        m = {"pageInfo": {"hasNextPage": more, "endCursor": "next"}, "edges": edges}
        return httpx.Response(200, json={"data": {"account": {"properties": [{"measurements": m}]}}})

    octo = Octopus("k", "A-1", httpx.Client(transport=httpx.MockTransport(reply)))
    rows = octo.half_hours("electricity", t, t + HOUR)
    assert cursors == [None, "next"]
    assert rows[0] == HalfHour(t, 0.788, 5.2, 0.93, 0.1261, 0.83)
    assert rows[1].pence is None  # Octopus gave no costs


class FakeOctopus:
    def __init__(self, first, last):
        self.first, self.last = first, last

    def half_hours(self, fuel, start, end):
        t, out = self.first, []
        while t < self.last:
            if start <= t < end:
                out.append(HalfHour(t, 0.5, 5.0, 1.0))
            t += HALF
        return out


def test_meter_store_fills_the_past_and_survives_a_restart(tmp_path):
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    octo = FakeOctopus(datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
    store = MeterStore(tmp_path / "meter.json", LONDON)
    for _ in range(10):
        store.update(octo, now)
    assert not store.filling
    days = store.complete_days("electricity")
    # 1 October starts at 23:00 UTC the day before, so it is short; the 50-half-hour clock change day is whole.
    assert days[0].day == date(2026, 10, 2) and days[-1].day == date(2026, 11, 30)
    assert next(d for d in days if d.day == date(2026, 10, 25)).kwh == 25.0
    again = MeterStore(tmp_path / "meter.json", LONDON)
    assert again.rows == store.rows and not again.filling
    assert again.billed_rates(now - timedelta(days=1)) and set(
        again.billed_rates(now - timedelta(days=1)).values()
    ) == {10.0}


class FakeSocket:
    def __init__(self, rows):
        self.rows, self.sent = rows, []
        self.replies = iter(
            [{"type": "auth_required"}, {"type": "auth_ok"}, {"id": 1, "success": True, "result": rows}]
        )

    def __call__(self, url, **kwargs):
        self.url = url
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def recv(self, timeout=None):
        return json.dumps(next(self.replies))

    def send(self, msg):
        self.sent.append(json.loads(msg))


def test_statistics_come_over_the_websocket():
    t = datetime(2026, 12, 1, tzinfo=UTC)
    sock = FakeSocket({"sensor.bar": [{"start": t.timestamp() * 1000, "mean": 17.5}]})
    stats = HAStats("https://ha:8123", "token", httpx.Client(), sock)
    stats.refresh(["sensor.bar"], t)
    assert sock.url == "wss://ha:8123/api/websocket"
    assert sock.sent[1]["statistic_ids"] == ["sensor.bar"]
    assert stats.means["sensor.bar"] == {t: 17.5}


def test_one_source_failing_leaves_the_rest(tmp_path):
    class Broken:
        means, changes = {}, {}

        def refresh(self, *a):
            raise OSError("down")

        forecast = half_hours = refresh

    s = Settings("k", "A", "http://ha", "t", "m", house=House(forecast="weather.x"))
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    h = house.HouseInsights(s, MeterStore(tmp_path / "m.json", UTC), Broken(), Rates(Tariff(), UTC))
    h.refresh(Broken(), now)
    assert h.insights([], now) == {}
    h.refresh(FakeOctopus(now - timedelta(days=60), now), now)
    assert "projected_bill" in h.insights([], now)


# Gas on a fixed tariff


def gas_rate(tariff="G-1R-OE-FIX-18M-26-12-16-G", state="0.090841"):
    return [
        {"entity_id": "sensor.octopus_energy_electricity_1_2_current_rate", "state": "0.3", "attributes": {}},
        {
            "entity_id": "sensor.octopus_energy_gas_1_2_current_rate",
            "state": state,
            "attributes": {"tariff": tariff} if tariff else {},
        },
    ]


@pytest.mark.parametrize("tariff", ["G-1R-OE-FIX-18M-26-12-16-G", "Octopus 12M Fixed December 2026"])
def test_a_fixed_tariff_gives_its_gas_price_in_pence(tariff):
    assert house.fixed_gas_price(gas_rate(tariff), None) == pytest.approx(9.0841)


@pytest.mark.parametrize("tariff", ["G-1R-VAR-22-11-01-G", "G-1R-SILVER-24-12-31-G"])
def test_other_tariffs_have_no_fixed_gas_price(tariff):
    assert house.fixed_gas_price(gas_rate(tariff), 9.0) is None


@pytest.mark.parametrize(
    "states", [[], gas_rate(None, "unavailable"), gas_rate(state="unknown"), gas_rate(state="nan"), gas_rate(state="0")]
)
def test_an_unreadable_gas_rate_keeps_the_last_fixed_price(states):
    assert house.fixed_gas_price(states, 9.0) == 9.0


def test_projected_bill_uses_a_fixed_gas_price_for_the_days_to_come():
    gas, temps = winter(61)  # to 30 November, all billed at 8p
    elec = [meter_day(d.day, 20.0, p=30.0) for d in gas]
    ahead = {date(2026, 12, 1) + timedelta(days=i): 3.0 for i in range(31)}
    args = (elec, gas, temps, ahead, Rates(Tariff(), UTC), date(2026, 12, 1), 1)
    usual = house.bill_insights(*args)["projected_bill"][1]
    fixed = house.bill_insights(*args, gas_price=10.0)["projected_bill"][1]
    assert fixed["gas"]["still_to_come_gbp"] == pytest.approx(usual["gas"]["still_to_come_gbp"] * 10 / 8, abs=0.02)
    assert fixed["previous_bill_gbp"] == usual["previous_bill_gbp"]


def test_cost_per_degree_uses_a_fixed_gas_price():
    gas, temps = winter()
    _, attrs = house.gas_insights(gas, temps, 0.85, 10.0)["gas_per_degree"]
    assert attrs["cost_per_degree_gbp"] == pytest.approx(1.0)
