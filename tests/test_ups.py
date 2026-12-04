from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from tests.test_cycle import NOW
from wattson import alerts, main
from wattson.alerts import Alerts
from wattson.config import BASE_CATEGORIES, AlertConfig, KnownLoad, Tariff
from wattson.devices import DeviceStore, find, usage
from wattson.homeassistant import HomeAssistant
from wattson.tariff import Rates

LONDON = ZoneInfo("Europe/London")
UID = "APC_Back-UPS BE850G2 _SERIAL_"


def nut(key, eid, device="ups"):
    return {"entity_id": eid, "device_id": device, "platform": "nut", "unique_id": UID + key}


def reading(eid, value, unit=None, kind=None):
    attrs = {"friendly_name": eid, **({"unit_of_measurement": unit} if unit else {})}
    return {"entity_id": eid, "state": value, "attributes": {**attrs, **({"device_class": kind} if kind else {})}}


def ups_home(nominal="520", real=False):
    entities = [
        nut("ups.load", "sensor.ups_load"),
        nut("ups.realpower.nominal", "sensor.ups_nominal_real_power"),
        nut("ups.status", "sensor.ups_status_data"),
        nut("ups.status.display", "sensor.ups_status"),
        nut("battery.runtime", "sensor.ups_battery_runtime"),
        nut("battery.charge", "sensor.ups_battery_charge"),
    ]
    states = [
        reading("sensor.ups_load", "23", "%"),
        reading("sensor.ups_nominal_real_power", nominal, "W", "power"),
        reading("sensor.ups_status_data", "OL"),
        reading("sensor.ups_battery_runtime", "1374", "s", "duration"),
        reading("sensor.ups_battery_charge", "100", "%", "battery"),
    ]
    if real:
        entities.append(nut("ups.realpower", "sensor.ups_real_power"))
        states.append(reading("sensor.ups_real_power", "118", "W", "power"))
    devices = [{"id": "ups", "name": "Ups", "manufacturer": "American Power Conversion", "model": "Back-UPS BE850G2"}]
    return find(entities, devices, [], states)


def test_a_ups_counts_as_a_device_from_its_load_and_rating():
    found = ups_home()
    # Its rated watts is a power sensor too, but it isn't something using power.
    assert [d["entity"] for d in found] == ["sensor.ups_load"]
    ups = found[0]
    assert (ups["group"], ups["unit"], ups["full_w"], ups["watts"]) == ("UPS", "%", 520.0, 119.6)
    assert ups["ups"] == {"status": "sensor.ups_status_data", "runtime": "sensor.ups_battery_runtime"}


def test_a_ups_without_a_rating_is_left_out_and_one_with_real_watts_is_found_as_usual():
    assert [d["entity"] for d in ups_home(nominal="unavailable")] == []
    found = ups_home(real=True)
    assert [(d["entity"], d["watts"]) for d in found] == [("sensor.ups_real_power", 118.0)]


def test_a_ups_load_is_counted_in_watts(tmp_path):
    s = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    s.set_found(ups_home(), {})
    s.assign({"entity": "sensor.ups_load", "category": "computing", "name": "Network cupboard"})
    assert s.loads() == [KnownLoad("sensor.ups_load", "computing", "%", 520.0)]
    assert s.upses() == [
        {"name": "Network cupboard", "status": "sensor.ups_status_data", "runtime": "sensor.ups_battery_runtime"}
    ]
    # Still counted after a restart, before Home Assistant has been asked again.
    again = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    assert again.loads() == [KnownLoad("sensor.ups_load", "computing", "%", 520.0)]

    class HA(HomeAssistant):
        def __init__(self):
            pass

        def _history(self, ids, start, end):
            return {"sensor.ups_load": [(NOW - timedelta(minutes=5), "25"), (NOW, "unavailable")]}

    series = HA().known_series(again.loads(), NOW - timedelta(hours=1), NOW)["computing"]
    assert series.at(NOW - timedelta(minutes=1)) == 130.0


def test_a_ups_load_is_priced():
    rates = Rates(Tariff(), LONDON, [])
    hours = {NOW - timedelta(hours=h): 25.0 for h in range(48)}
    used = usage(ups_home(), {"sensor.ups_load": hours}, {t: 30.0 for t in hours}, rates, NOW)["sensor.ups_load"]
    assert (used["days"], used["kwh"], used["gbp"], used["idle_w"]) == (2.0, 6.24, 1.87, 130)


class Phone:
    def __init__(self, tmp_path, quiet=("23:59", "00:00")):
        self.sent = []
        self.alerts = Alerts(
            AlertConfig(notify="notify.phone", quiet=list(quiet)),
            lambda title, text, tag: self.sent.append((title, text)),
            tmp_path / "alerts.json",
            LONDON,
        )


UPS = {"name": "UPS", "status": "sensor.ups_status_data", "runtime": "sensor.ups_battery_runtime"}
T = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)


def test_a_power_cut_and_its_end_are_each_told_once(tmp_path):
    p = Phone(tmp_path)
    a = p.alerts
    went = [(T, "OL"), (T + timedelta(minutes=1), "OB DISCHRG")]
    assert not alerts.power_cut(a, UPS, went, [], T + timedelta(minutes=1))
    runtime = [(T + timedelta(minutes=2), "1200"), (T + timedelta(minutes=3), "unavailable")]
    assert alerts.power_cut(a, UPS, [], runtime, T + timedelta(minutes=3))
    assert not alerts.power_cut(a, UPS, [(T + timedelta(minutes=4), "OB DISCHRG LB")], [], T + timedelta(minutes=5))
    # Reloaded, as after a restart.
    a = Phone(tmp_path).alerts
    a._send = lambda title, text, tag: p.sent.append((title, text))
    assert alerts.power_cut(a, UPS, [(T + timedelta(minutes=13), "OL CHRG")], [], T + timedelta(minutes=15))
    assert not alerts.power_cut(a, UPS, [], [], T + timedelta(minutes=20))
    assert p.sent == [
        (
            "Power cut",
            "The UPS has been running on its battery since 14:01. At this load it can last about 20 more minutes.",
        ),
        ("The power is back", "It was off from 14:01 to 14:13, 12 minutes."),
    ]


def test_a_blip_is_ignored_and_a_cut_in_the_night_is_told_in_the_morning(tmp_path):
    p = Phone(tmp_path, quiet=("22:00", "07:30"))
    a = p.alerts
    blip = [(T, "OB DISCHRG"), (T + timedelta(seconds=20), "OL")]
    assert not alerts.power_cut(a, UPS, blip, [], T + timedelta(minutes=5))
    night = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
    assert not alerts.power_cut(a, UPS, [(night, "OB")], [], night + timedelta(minutes=5))
    assert not alerts.power_cut(a, UPS, [(night + timedelta(minutes=40), "OL")], [], night + timedelta(hours=1))
    morning = datetime(2026, 12, 4, 7, 35, tzinfo=UTC)
    assert alerts.power_cut(a, UPS, [], [], morning)
    assert p.sent == [("There was a power cut", "It was off from 02:00 to 02:40, 40 minutes.")]


def test_power_cuts_looks_back_to_the_last_poll(tmp_path):
    p = Phone(tmp_path)
    asked = []

    class HA:
        def raw_history(self, ids, start, end):
            asked.append((ids, start))
            return {"sensor.ups_status_data": [(start, "OL")]}

    main.power_cuts(p.alerts, HA(), [UPS], T)
    main.power_cuts(p.alerts, HA(), [UPS], T + timedelta(minutes=5))
    main.power_cuts(p.alerts, HA(), [UPS], T + timedelta(days=3))
    ids = ["sensor.ups_status_data", "sensor.ups_battery_runtime"]
    assert asked == [(ids, T - timedelta(minutes=10)), (ids, T), (ids, T + timedelta(days=2))]
    assert p.sent == []
