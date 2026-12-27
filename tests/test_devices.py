import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest

from tests.test_cycle import NOW, FakeHA, FakeOctopus, FakePub
from wattson import main
from wattson.allocate import StepSeries
from wattson.config import BASE_CATEGORIES, KnownLoad, Settings, Tariff
from wattson.devices import DeviceStore, Refused, find, typical, usage
from wattson.hastats import HAStats
from wattson.homeassistant import HomeAssistant
from wattson.ledger import Ledger
from wattson.publish import Publisher
from wattson.tariff import Rates
from wattson.timeline import Timeline
from wattson.web import Dashboard


def entity(eid, device, platform="tplink", **kw):
    return {"entity_id": eid, "device_id": device, "platform": platform, "unique_id": eid, **kw}


def state(eid, value, unit="W", kind="power", name=None):
    attrs = {"device_class": kind, "unit_of_measurement": unit, "friendly_name": name or eid}
    return {"entity_id": eid, "state": value, "attributes": attrs}


def home():
    devices = [
        {"id": "strip", "name": "Desk strip", "manufacturer": "TP-Link", "model": "P304M", "area_id": "office"},
        *({"id": f"s{i}", "name": f"Socket {i}", "via_device_id": "strip"} for i in (1, 2)),
        {"id": "hub", "name": "Bridge", "model": "Gateway"},
        {"id": "plug", "name": "plug 1", "name_by_user": "Freezer plug", "via_device_id": "hub"},
        {"id": "ev", "name": "Charger"},
        {"id": "mini", "name": "Meter"},
        {"id": "wattson", "name": "Wattson"},
    ]
    entities = [
        entity("sensor.strip_power", "strip"),
        entity("sensor.s1_power", "s1"),
        entity("sensor.s2_power", "s2"),
        entity("sensor.s1_energy", "s1"),
        entity("sensor.plug_power", "plug", "tuya"),
        entity("sensor.ev_power", "ev", "ohme"),
        entity("sensor.demand", "mini", "octopus_energy"),
        entity("sensor.wattson_kettle_power", "wattson", "mqtt", unique_id="wattson_kettle_power"),
        entity("sensor.disabled_power", "plug", "tuya"),
    ]
    states = [
        state("sensor.strip_power", "150.04"),
        state("sensor.s1_power", "100", name="Socket 1 Power"),
        state("sensor.s2_power", "50", name="Socket 2 Power"),
        state("sensor.s1_energy", "5", "kWh", "energy"),
        state("sensor.plug_power", "unavailable"),
        state("sensor.ev_power", "7.2", "kW"),
        state("sensor.demand", "900"),
        state("sensor.wattson_kettle_power", "0"),
    ]
    return find(entities, devices, [{"area_id": "office", "name": "Office"}], states)


def store(tmp_path, base=()):
    s = DeviceStore(tmp_path / "devices.json", list(base), BASE_CATEGORIES)
    s.set_found(home(), {})
    return s


def test_finds_devices_and_the_sockets_of_a_strip():
    found = {d["entity"]: d for d in home()}
    assert set(found) == {
        "sensor.strip_power",
        "sensor.s1_power",
        "sensor.s2_power",
        "sensor.plug_power",
        "sensor.ev_power",
    }
    assert found["sensor.s1_power"]["parent"] == "strip" and found["sensor.s1_power"]["group"] == "Desk strip"
    assert (found["sensor.s1_power"]["area"], found["sensor.s1_power"]["label"]) == ("Office", "Socket 1")
    assert found["sensor.strip_power"]["parent"] is None and found["sensor.strip_power"]["watts"] == 150.0
    assert found["sensor.plug_power"]["parent"] is None  # a bridge isn't a strip
    assert found["sensor.plug_power"]["name"] == "Freezer plug" and found["sensor.plug_power"]["watts"] is None
    assert found["sensor.ev_power"]["watts"] == 7200


def test_each_socket_has_its_own_category_and_choices_last(tmp_path):
    s = store(tmp_path)
    s.assign({"entity": "sensor.s1_power", "category": "computing", "name": "  NAS\n "})
    s.assign({"entity": "sensor.s2_power", "new_category": "Fish tank"})
    again = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    assert again.loads() == [
        KnownLoad("sensor.s1_power", "computing", "W"),
        KnownLoad("sensor.s2_power", "fish_tank", "W"),
    ]
    assert again.labels() == {"computing": "Computers and network", "fish_tank": "Fish tank"}
    again.set_found(home(), {"sensor.s1_power": {"kwh": 1}})
    view = {d["entity"]: d for d in again.view()["devices"]}
    assert (view["sensor.s1_power"]["called"], view["sensor.s1_power"]["category"]) == ("NAS", "computing")
    # The same name again is the same category.
    again.assign({"entity": "sensor.plug_power", "new_category": "fish TANK"})
    assert again.loads()[-1].category == "fish_tank"
    again.assign({"entity": "sensor.s1_power", "category": None})
    assert [k.entity_id for k in again.loads()] == ["sensor.s2_power", "sensor.plug_power"]


def test_a_choice_wins_over_the_config_file(tmp_path):
    s = store(tmp_path, [KnownLoad("sensor.ev_power", "ev", "kW"), KnownLoad("sensor.other", "laundry")])
    assert {k.entity_id: k.category for k in s.loads()} == {"sensor.ev_power": "ev", "sensor.other": "laundry"}
    assert next(d for d in s.view()["devices"] if d["entity"] == "sensor.ev_power")["from_config"]
    s.assign({"entity": "sensor.ev_power", "category": None})
    assert [k.entity_id for k in s.loads()] == ["sensor.other"]


def test_a_strip_and_its_sockets_are_not_counted_twice(tmp_path):
    s = store(tmp_path)
    s.assign({"entity": "sensor.s1_power", "category": "computing"})
    with pytest.raises(Refused, match="not both"):
        s.assign({"entity": "sensor.strip_power", "category": "computing"})
    s.assign({"entity": "sensor.s1_power", "category": None})
    s.assign({"entity": "sensor.strip_power", "category": "computing"})
    with pytest.raises(Refused, match="whole strip"):
        s.assign({"entity": "sensor.s2_power", "category": "computing"})


@pytest.mark.parametrize(
    "change",
    [
        None,
        [],
        {"entity": "sensor.nope", "category": "ev"},
        {"entity": "switch.s1", "category": "ev"},
        {"entity": "sensor.s1_power", "category": "background"},
        {"entity": "sensor.s1_power", "category": "no_such"},
        {"entity": "sensor.s1_power", "category": 5},
        {"entity": "sensor.s1_power", "new_category": "Always on"},
        {"entity": "sensor.s1_power", "new_category": "!!!"},
        {"entity": "sensor.s1_power", "new_category": 7},
        {"entity": "sensor.s1_power", "category": "ev", "name": {}},
    ],
)
def test_bad_changes_are_refused_and_change_nothing(tmp_path, change):
    s = store(tmp_path)
    with pytest.raises(Refused):
        s.assign(change)
    assert s.loads() == [] and s.labels() == {} and not (tmp_path / "devices.json").exists()


def test_usage_comes_from_hourly_averages_at_the_price_paid():
    now = datetime(2026, 12, 3, tzinfo=UTC)
    hours = {now - timedelta(hours=i): 50.0 if i % 4 else 250.0 for i in range(1, 49)}
    out = usage(home(), {"sensor.s1_power": hours}, {}, Rates(Tariff(), UTC), now)
    u = out["sensor.s1_power"]
    assert u["kwh"] == 4.8 and u["days"] == 2.0 and u["idle_w"] == 50
    assert 4.8 * 0.066 < u["gbp"] < 4.8 * 0.3585
    assert set(out) == {"sensor.s1_power"}


def test_the_next_poll_counts_a_new_category(tmp_path):
    class HA(FakeHA):
        def known_series(self, loads, start, end, each=None):
            self.asked = loads
            return {k.category: StepSeries([(start, 120.0)]) for k in loads}

        def switched_entities(self, loads):
            return {}

        def on_off_history(self, ids, start, end):
            return {}

    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path, switched_loads=[])
    devices, ha, pub = store(tmp_path), HA(), FakePub()
    devices.assign({"entity": "sensor.s1_power", "new_category": "Fish tank"})
    with mock.patch.object(main, "datetime", SimpleNamespace(now=lambda tz=None: NOW)):
        main.cycle(
            s,
            FakeOctopus(),
            ha,
            Ledger(tmp_path / "state.json", UTC),
            pub,
            Rates(s.tariff, UTC),
            main.Buffer(),
            devices=devices,
        )
    assert [k.entity_id for k in ha.asked] == ["sensor.s1_power"]
    assert "fish_tank" in s.categories and s.category_labels["fish_tank"] == "Fish tank"
    hours = pub.day.samples / 360
    assert pub.day.kwh["fish_tank"] == pytest.approx(0.12 * hours, rel=0.01)


def test_a_new_category_is_announced_to_home_assistant():
    s = Settings("k", "A-1", "http://ha", "t", "mqtt")
    pub, sent = Publisher(s), []
    pub.client.publish = lambda topic, payload, retain=False: sent.append((topic, payload))
    day = SimpleNamespace(day="2026-12-01", kwh={}, pence={}, kettle_starts=[], ev_peak_kwh=0.0, events=[])
    pub._discovery()
    sent.clear()
    pub.publish(day, {}, 300, 5, 50.0)
    assert not any(t.endswith("/config") for t, _ in sent)
    s.known_loads, s.category_labels = [KnownLoad("sensor.a", "fish_tank")], {"fish_tank": "Fish tank"}
    pub.publish(day, {}, 300, 5, 50.0)
    configs = {t: json.loads(p) for t, p in sent if t.endswith("/config")}
    assert configs["homeassistant/sensor/wattson/fish_tank_power/config"]["name"] == "Fish tank power"


# Changing things from the page


@pytest.fixture
def site(tmp_path):
    s = store(tmp_path)
    d = Dashboard("127.0.0.1", 0, Timeline(tmp_path / "days", UTC), s, names=["wattson.example"])
    d.start()
    with httpx.Client(base_url=f"http://127.0.0.1:{d.port}") as c:
        yield d, s, c
    d.close()


GOOD = {"entity": "sensor.s1_power", "category": "ev"}
OURS = {"X-Wattson": "1"}


def test_the_page_can_set_a_category(site):
    _, s, c = site
    r = c.post("/api/device", json=GOOD, headers=OURS)
    assert r.status_code == 200 and s.loads() == [KnownLoad("sensor.s1_power", "ev", "W")]
    assert c.get("/api/devices.json").json() == r.json()
    r = c.post("/api/device", json=GOOD | {"category": "background"}, headers=OURS)
    assert r.status_code == 400 and "doesn't exist" in r.json()["error"]


@pytest.mark.parametrize(
    "headers",
    [
        {},  # any website could send this
        OURS | {"Origin": "http://evil.example"},
        OURS | {"Content-Type": "text/plain"},
        OURS | {"Host": "evil.example"},  # a name pointed at this machine
        OURS | {"Host": "evil.example", "Origin": "http://evil.example"},
    ],
)
def test_other_websites_cannot_change_anything(site, headers):
    _, s, c = site
    h = {"Content-Type": "application/json"} | headers
    assert c.post("/api/device", content=json.dumps(GOOD), headers=h).status_code == 403
    assert s.loads() == []
    assert c.options("/api/device").status_code == 501  # so a browser never gets permission to send the header


def test_known_names_and_sizes(site):
    d, s, c = site
    for host in ("wattson.example", f"10.0.0.5:{d.port}", "wattson.local", f"[::1]:{d.port}"):
        h = OURS | {"Host": host, "Origin": f"http://{host}"}
        assert c.post("/api/device", json=GOOD, headers=h).status_code == 200
    assert c.post("/api/device", json=GOOD | {"name": "x" * 3000}, headers=OURS).status_code == 400
    for body in ("[" * 1900, "{", "\xff"):
        r = c.post("/api/device", content=body.encode("latin-1"), headers=OURS | {"Content-Type": "application/json"})
        assert r.status_code == 400
    assert c.post("/api/other", json=GOOD, headers=OURS).status_code == 404


def test_changes_can_be_turned_off(tmp_path):
    s = store(tmp_path)
    d = Dashboard("127.0.0.1", 0, Timeline(tmp_path / "days", UTC), s, editable=False)
    d.start()
    try:
        assert httpx.post(f"http://127.0.0.1:{d.port}/api/device", json=GOOD, headers=OURS).status_code == 404
        assert s.loads() == []
    finally:
        d.close()


def test_registries_come_in_one_connection():
    class Socket:
        def __init__(self):
            self.sent = []

        def __call__(self, url, **kw):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def recv(self, timeout=None):
            last = self.sent[-1] if self.sent else None
            if last is None:
                return json.dumps({"type": "auth_required"})
            if last["type"] == "auth":
                return json.dumps({"type": "auth_ok"})
            return json.dumps({"id": last["id"], "success": True, "result": [last["type"]]})

        def send(self, msg):
            self.sent.append(json.loads(msg))

    out = HAStats("http://ha", "t", httpx.Client(), Socket()).registries()
    assert out == (["config/entity_registry/list"], ["config/device_registry/list"], ["config/area_registry/list"])


# Lights and sockets a plug feeds


def test_switchables_are_lights_and_strip_sockets_with_their_rooms():
    from wattson.devices import switchables

    entities = [
        {"entity_id": "light.deck", "device_id": "d1", "area_id": None},
        {"entity_id": "light.deck_segment_001", "device_id": "d1"},
        {"entity_id": "light.group", "device_id": None},
        {"entity_id": "switch.bar_strip_switch_3", "device_id": "d2"},
        {"entity_id": "switch.bar_strip_child_lock", "device_id": "d2"},
        {"entity_id": "switch.tv_autoplay", "device_id": "d3"},
        {"entity_id": "switch.office_surge_protector_msp843p_switch_2", "device_id": "d4"},
        {"entity_id": "switch.office_surge_protector_msp843p_do_not_disturb", "device_id": "d4"},
    ]
    devices = [
        {"id": "d1", "name": "Deck", "area_id": "garden"},
        {"id": "d2", "name": "Bar surge protector", "model": "power strip", "area_id": "bar"},
        {"id": "d3", "name": "Bar", "model": "Sonos"},
        {"id": "d4", "name": "Office surge protector", "model": "7.0.0", "area_id": "office"},
    ]
    areas = [
        {"area_id": "garden", "name": "Garden"},
        {"area_id": "bar", "name": "Bar"},
        {"area_id": "office", "name": "Office"},
    ]
    states = [{"entity_id": e["entity_id"], "attributes": {"friendly_name": e["entity_id"]}} for e in entities]
    states[2]["attributes"]["entity_id"] = ["light.deck"]
    out = switchables(entities, devices, areas, states)
    assert [(x["entity"], x["area"]) for x in out] == [
        ("switch.bar_strip_switch_3", "Bar"),
        ("light.deck", "Garden"),
        ("switch.office_surge_protector_msp843p_switch_2", "Office"),  # a surge protector is a strip too
    ]


def test_a_plug_can_feed_lights_and_keeps_them_when_renamed(tmp_path):
    s = store(tmp_path)
    s.set_found(s._found, {}, None, [{"entity": "light.deck", "name": "Deck", "area": "Garden"}])
    s.assign({"entity": "sensor.s1_power", "category": "ev", "feeds": ["light.deck"]})
    assert s.feeds() == {
        "light.deck": {"plug": "sensor.s1_power", "category": "ev", "plug_name": "Socket 1", "name": "Deck"}
    }
    s.assign({"entity": "sensor.s1_power", "category": "ev", "name": "Garden"})
    assert s.feeds()["light.deck"]["plug_name"] == "Garden"
    assert {d["entity"]: d["feeds"] for d in s.view()["devices"]}["sensor.s1_power"] == ["light.deck"]
    with pytest.raises(Refused, match="doesn't have"):
        s.assign({"entity": "sensor.s1_power", "category": "ev", "feeds": ["light.nope"]})
    with pytest.raises(Refused, match="another plug"):
        s.assign({"entity": "sensor.s2_power", "category": "ev", "feeds": ["light.deck"]})
    s.assign({"entity": "sensor.s1_power", "category": None})
    assert s.feeds() == {}  # a device that isn't separated isn't measured


# Guesses at the baseload


def test_baseload_guesses_start_filled_and_can_be_changed(tmp_path):
    s = store(tmp_path)
    assert s.view()["estimates"][0]["name"] == "Smart speakers, displays and clocks"
    s.assign({"estimates": [{"name": " Fish tank ", "watts": 40}]})
    assert s.view()["estimates"] == [{"name": "Fish tank", "watts": 40.0, "hours": 24.0}]
    again = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    assert again.view()["estimates"] == [{"name": "Fish tank", "watts": 40.0, "hours": 24.0}]
    s.assign({"estimates": []})
    assert s.view()["estimates"] == []  # an empty list is kept, not refilled with the first guesses
    for bad, why in [
        ([{"name": "", "watts": 5}], "needs a name"),
        ([{"name": "x", "watts": -1}], "0 to 5000"),
        ([{"name": "x", "watts": True}], "0 to 5000"),
        ("lots", "Up to"),
        ([{"name": "x", "watts": 1}] * 41, "Up to"),
        ([{"name": "x", "watts": 1, "hours": 25}], "0 to 24"),
        ([{"name": "x", "watts": 1, "on": "sensor.nothing"}], "no longer has that plug"),
        ([{"name": "x", "watts": 1, "category": "made_up"}], "doesn't exist"),
    ]:
        with pytest.raises(Refused, match=why):
            s.assign({"estimates": bad})


def test_the_page_can_save_guesses(site):
    _, s, c = site
    r = c.post("/api/device", json={"estimates": [{"name": "Router", "watts": 12}]}, headers=OURS)
    assert r.status_code == 200 and r.json()["estimates"] == [{"name": "Router", "watts": 12.0, "hours": 24.0}]


def test_an_estimate_can_be_part_time_in_a_room_and_on_a_measured_plug(tmp_path):
    s = store(tmp_path)
    s.assign(
        {
            "estimates": [
                {"name": "Raspberry Pis", "watts": 12, "hours": 24, "room": " Office ", "on": "sensor.s1_power"},
                {"name": "Hair dryer", "watts": 1800, "hours": 0.2, "category": "ev"},
            ]
        }
    )
    assert s.view()["estimates"] == [
        {"name": "Raspberry Pis", "watts": 12.0, "hours": 24.0, "room": "Office", "on": "sensor.s1_power"},
        {"name": "Hair dryer", "watts": 1800.0, "hours": 0.2, "category": "ev"},
    ]


# Things that only say when they are on


def test_signal_choices_are_media_players_trackers_and_running_sensors():
    from wattson.devices import signal_choices

    entities = [
        {"entity_id": "media_player.living_room_tv", "device_id": "d1"},
        {"entity_id": "device_tracker.rowan_pc", "platform": "asuswrt"},
        {"entity_id": "device_tracker.arlopc", "platform": "asuswrt", "disabled_by": "integration"},
        {"entity_id": "device_tracker.pixel", "platform": "mobile_app"},
        {"entity_id": "binary_sensor.nest_heating"},
        {"entity_id": "binary_sensor.fridge_door"},
        {"entity_id": "media_player.everywhere"},
        {"entity_id": "sensor.tv_power"},
    ]
    states = [{"entity_id": e["entity_id"], "state": "off", "attributes": {}} for e in entities]
    states[0]["attributes"]["friendly_name"] = "Living Room TV"
    states[4]["attributes"]["device_class"] = "heat"
    states[5]["attributes"]["device_class"] = "door"
    states[6]["attributes"]["entity_id"] = ["media_player.living_room_tv"]  # a group
    out = signal_choices(
        entities, [{"id": "d1", "area_id": "lounge"}], [{"area_id": "lounge", "name": "Lounge"}], states
    )
    assert [(x["entity"], x["kind"], x["area"]) for x in out] == [
        ("device_tracker.rowan_pc", "On the network", None),
        ("binary_sensor.nest_heating", "Says when it's running", None),
        ("media_player.living_room_tv", "TVs and speakers", "Lounge"),
    ]


def test_a_signal_can_be_linked_renamed_and_unlinked(tmp_path):
    s = store(tmp_path)
    s.set_found(s._found, {}, None, None, [{"entity": "media_player.tv", "name": "Living Room TV", "kind": "x"}])
    s.assign({"signal": "media_player.tv", "new_category": "TV and games"})
    assert s.signals() == {"media_player.tv": {"name": "Living Room TV", "category": "tv_and_games"}}
    s.assign({"signal": "media_player.tv", "category": "tv_and_games", "name": "Big telly"})
    again = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    assert again.signals()["media_player.tv"] == {"name": "Big telly", "category": "tv_and_games"}
    assert again.view()["signals"] == [{"entity": "media_player.tv", "name": "Big telly", "category": "tv_and_games"}]
    with pytest.raises(Refused, match="doesn't have"):
        s.assign({"signal": "media_player.nope", "category": "tv_and_games"})
    with pytest.raises(Refused, match="doesn't have"):
        s.assign({"signal": "sensor.tv_power", "category": "tv_and_games"})
    with pytest.raises(Refused, match="works that one out"):
        s.assign({"signal": "media_player.tv", "new_category": "Background"})
    s.assign({"signal": "media_player.tv", "category": None})
    assert s.signals() == {} and s.view()["signals"] == []


def test_the_page_can_link_a_signal(site):
    _, s, c = site
    s.set_found(s._found, {}, None, None, [{"entity": "device_tracker.rowan_pc", "name": "ROWAN-PC", "kind": "x"}])
    r = c.post("/api/device", json={"signal": "device_tracker.rowan_pc", "category": "computing"}, headers=OURS)
    assert r.status_code == 200 and r.json()["signals"][0]["entity"] == "device_tracker.rowan_pc"


# Devices that stay on while their sensor is offline


def readings(hours=48, watts=30.0):
    return {NOW - timedelta(days=9, hours=h): watts + (h % 2) * 10 for h in range(hours)}


def reported(s, means):
    s.set_found(home(), {}, usual=typical(home(), means))


def test_a_device_that_stays_on_keeps_its_average_when_its_readings_are_gone(tmp_path):
    s = store(tmp_path)
    change = {"entity": "sensor.plug_power", "category": "refrigeration", "stays_on": True}
    with pytest.raises(Refused, match="a day of its readings"):
        s.assign(change)
    reported(s, {"sensor.plug_power": readings(23)})
    with pytest.raises(Refused):
        s.assign(change)
    reported(s, {"sensor.plug_power": readings()})
    s.assign(change)
    assert s.loads() == [KnownLoad("sensor.plug_power", "refrigeration", "W", None, 35.0)]
    s.assign({"entity": "sensor.plug_power", "category": "refrigeration", "name": "Fridge"})  # a rename keeps it
    reported(s, {})
    again = store(tmp_path)
    assert again.loads()[0].offline_w == 35.0
    shown = next(d for d in again.view()["devices"] if d["entity"] == "sensor.plug_power")
    assert shown["stays_on"] and shown["usual"]["seen"] == (NOW - timedelta(days=9) + timedelta(hours=1)).isoformat()
    reported(again, {"sensor.plug_power": readings(watts=50.0)})  # it came back and draws more now
    assert store(tmp_path).loads()[0].offline_w == 55.0
    again.assign({"entity": "sensor.plug_power", "category": "refrigeration", "stays_on": False})
    assert again.loads()[0].offline_w is None
    with pytest.raises(Refused):
        again.assign({**change, "stays_on": "yes"})


def test_typical_power_is_in_watts():
    assert typical(home(), {"sensor.ev_power": dict.fromkeys(readings(24), 7.0)})["sensor.ev_power"]["watts"] == 7000.0


@pytest.mark.parametrize(
    ("history", "before", "after"),
    [
        (None, 34.0, 34.0),  # Home Assistant has nothing at all
        ([(-30, "unavailable")], 34.0, 34.0),  # began in the middle of the time asked for
        ([(-60, "90"), (-20, "unavailable")], 90.0, 34.0),
        ([(-60, "unavailable"), (-20, "0")], 34.0, 0.0),  # back, and its compressor is off
    ],
)
def test_offline_time_counts_at_the_average_and_readings_win(history, before, after):
    class HA(HomeAssistant):
        def __init__(self):
            pass

        def _history(self, ids, start, end):
            pts = [(NOW + timedelta(minutes=m), v) for m, v in history or []]
            return {"sensor.fridge": pts, "sensor.washer": pts} if pts else {}

    loads = [KnownLoad("sensor.fridge", "refrigeration", offline_w=34.0), KnownLoad("sensor.washer", "laundry")]
    each = {}
    out = HA().known_series(loads, NOW - timedelta(hours=1), NOW, each)
    fridge = out["refrigeration"]
    assert (fridge.at(NOW - timedelta(minutes=40)), fridge.at(NOW)) == (before, after)
    assert each["sensor.fridge"].at(NOW) == after
    if history and history[-1][1] == "unavailable":
        assert out["laundry"].at(NOW) == 0.0  # nothing is assumed for a device that wasn't ticked
