from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx

from wattson.homeassistant import HomeAssistant
from wattson.meterfeed import LOOK_AGAIN, MeterFeed, read

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 26, 1, 10, tzinfo=UTC)
AT = "2026-12-26T01:09:00+00:00"
E = "sensor.octopus_energy_electricity_1_2_current_"
G = "sensor.octopus_energy_gas_1_2_current_"


def slots(*hours):
    return [{"start": f"2026-12-26T{h}:00+00:00"} for h in hours]


def state(eid, value, reset="2026-12-26T00:00:00+00:00", at=AT, reported=None, **attrs):
    attrs = {"last_reset": reset} | attrs
    return {
        "entity_id": eid,
        "state": str(value),
        "attributes": attrs,
        "last_updated": at,
        "last_reported": reported or at,
    }


def house(**over):
    s = {
        "w": state(E + "demand", 1176.0),
        "kwh": state(E + "accumulative_consumption", 1.234, charges=slots("00:00", "00:30", "01:00")),
        "gbp": state(E + "accumulative_cost", 0.6),
        "gas_kwh": state(G + "accumulative_consumption_kwh", 0.12342),
        "gas_gbp": state(G + "accumulative_cost", 0.3),
    }
    return list((s | over).values())


def test_both_fuels():
    ts = int(datetime.fromisoformat(AT).timestamp())
    assert read(house(), NOW, LONDON) == {
        "elec": {"w": 1176, "w_at": ts, "kwh": 1.23, "gbp": 0.6, "at": ts, "est": False},
        "gas": {"kwh": 0.12, "gbp": 0.3, "at": ts},
    }


def test_yesterdays_totals_are_not_todays():
    old = "2026-12-25T00:00:00+00:00"
    out = read(house(kwh=state(E + "accumulative_consumption", 33.4, reset=old)), NOW, LONDON)
    assert out["elec"]["kwh"] is None and out["elec"]["w"] == 1176


def test_the_day_is_local_in_summer():
    now = datetime(2026, 6, 30, 23, 30, tzinfo=UTC)  # 00:30 on 1 July
    s = state(E + "accumulative_consumption", 0.4, reset="2026-06-30T23:00:00+00:00")
    assert read([s], now, LONDON)["elec"]["kwh"] == 0.4


def test_a_missing_half_hour_makes_the_cost_an_estimate():
    for present in (("00:30", "01:00"), ("00:00", "01:00")):
        kwh = state(E + "accumulative_consumption", 1.2, charges=slots(*present))
        assert read(house(kwh=kwh), NOW, LONDON)["elec"]["est"] is True


def test_unavailable_and_missing_sensors_are_null():
    out = read(house(w=state(E + "demand", "unavailable")), NOW, LONDON)
    assert out["elec"]["w"] is None and out["elec"]["kwh"] == 1.23
    out = read([], NOW, LONDON)
    assert out["elec"]["w"] is None and out["gas"] == {"kwh": None, "gbp": None, "at": None}


def test_export_meters_are_ignored():
    export = state("sensor.octopus_energy_electricity_1_9_export_current_demand", 5)
    marked = state("sensor.octopus_energy_electricity_1_0_current_demand", 6, is_export=True)
    assert read([export, marked, *house()], NOW, LONDON)["elec"]["w"] == 1176


def test_unchanged_gas_still_counts_as_fresh():
    gas = state(G + "accumulative_consumption_kwh", 0.1, at="2026-12-26T00:01:00+00:00", reported=AT)
    assert read(house(gas_kwh=gas), NOW, LONDON)["gas"]["at"] == int(datetime.fromisoformat(AT).timestamp())


class Web:
    def __init__(self):
        self.docs = []

    def put(self, name, data):
        self.docs.append((name, data))


def feed(asked, states, down):
    def answer(req):
        asked.append(req.url.path)
        if down:
            return httpx.Response(503)
        if req.url.path == "/api/states":
            return httpx.Response(200, json=states)
        found = [s for s in states if req.url.path.endswith("/" + s["entity_id"])]
        return httpx.Response(200, json=found[0]) if found else httpx.Response(404)

    ha = HomeAssistant("http://ha", "t", httpx.Client(transport=httpx.MockTransport(answer)))
    web = Web()
    return MeterFeed(ha, web, LONDON), web


def test_looks_up_only_its_own_sensors_after_the_first_time():
    asked, states = [], house() + [state("sensor.other", 1)]
    f, web = feed(asked, states, [])
    f.refresh(NOW)
    f.refresh(NOW)
    assert asked.count("/api/states") == 1 and len(asked) == 6
    assert web.docs[0] == web.docs[1] and web.docs[0][0] == "meter"


def test_a_renamed_sensor_is_found_again():
    asked, states = [], house()
    f, web = feed(asked, states, [])
    f.refresh(NOW)
    states[0] = state("sensor.octopus_energy_electricity_1_3_current_demand", 900)
    f.refresh(NOW)
    f.refresh(NOW)
    assert web.docs[-1][1]["elec"]["w"] == 900


def test_home_assistant_down_keeps_the_last_figures():
    down = []
    f, web = feed([], house(), down)
    f.refresh(NOW)
    down.append(1)
    f.refresh(NOW)
    assert len(web.docs) == 1
    down.clear()
    f.refresh(NOW)
    assert len(web.docs) == 2


def test_a_sensor_that_turns_up_late_is_found():
    asked, states = [], house()
    gas = states.pop(3)
    f, web = feed(asked, states, [])
    f.refresh(NOW)
    assert web.docs[-1][1]["gas"]["kwh"] is None
    states.append(gas)
    for _ in range(LOOK_AGAIN):
        f.refresh(NOW)
    assert web.docs[-1][1]["gas"]["kwh"] == 0.12
