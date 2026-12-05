from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from wattson import main
from wattson.ambient import Ambient
from wattson.config import Settings, SwitchedLoad
from wattson.ledger import Ledger
from wattson.models import Sample
from wattson.tariff import Rates
from wattson.tempest import Reading

NOW = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
LAMP_ON = [(NOW - timedelta(hours=h, minutes=40), NOW - timedelta(hours=h, minutes=10)) for h in range(1, 10)]


def lamp_watts(t):
    return 60.0 if any(a <= t < b for a, b in LAMP_ON) else 0.0


class FakeOctopus:
    def telemetry(self, start, end):
        out, t = [], max(start, NOW - timedelta(hours=12))
        while t < end - timedelta(minutes=3):
            out.append(Sample(t, 300 + lamp_watts(t)))
            t += timedelta(seconds=10)
        return out


class FakeHA:
    def states(self):
        return []

    def dispatches(self, pattern, now, planned=None):
        return []

    def known_series(self, loads, start, end, each=None):
        return {}

    def switched_entities(self, loads):
        return {"light.lamp": loads[0]}

    def on_off_history(self, ids, start, end):
        ch = [(start, False)]
        for a, b in LAMP_ON:
            ch += [(a, True), (b, False)]
        return {"light.lamp": ch}


class FakeTempest:
    def readings(self, start, end):
        return [
            Reading(start + timedelta(minutes=i), 4.0, 0.0) for i in range(int((end - start).total_seconds() // 60))
        ]


class FakePub:
    def publish(self, *args):
        self.day = args[0]

    def publish_insights(self, insights):
        self.insights = insights


def test_a_poll_learns_the_lamp_and_publishes_insights(tmp_path):
    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path, switched_loads=[SwitchedLoad("light.*")])
    ledger = Ledger(tmp_path / "state.json", UTC)
    amb = Ambient(UTC, 51.5, -0.13)
    pub = FakePub()
    with (
        mock.patch.object(main, "datetime", SimpleNamespace(now=lambda tz=None: NOW)),
        mock.patch.object(main.analytics, "insights", wraps=main.analytics.insights) as insights,
    ):
        main.cycle(
            s,
            FakeOctopus(),
            FakeHA(),
            ledger,
            pub,
            Rates(s.tariff, UTC),
            main.Buffer(),
            amb,
            FakeTempest(),
            main.WeatherBuffer(),
        )
    assert len(ledger.state.light_steps) >= 4
    day = pub.day
    assert day.kwh["lighting"] == pytest.approx(0.06 * 0.5 * 9, rel=0.05)
    assert day.switches["light.lamp"]["starts"] == 9
    assert day.temp_mean == pytest.approx(4.0)
    assert day.dark_hours > 3
    ins = pub.insights
    assert ins["outdoor_temperature"][0] == 4.0
    assert ins["lights_on"][1]["lights"]["light.lamp"]["watts"] == 60
    assert ins["evening_lights_on"][0] is not None
    assert ins["daylight_hours_today"][0] == pytest.approx(8.15, abs=0.05)  # 07:46 to 15:55
    # Today is compared with a typical day up to the last reading counted, not up to the clock.
    assert insights.call_args.args[2] == ledger.last_ts < NOW - timedelta(minutes=10)


class PluggedHA(FakeHA):
    """The lamp is plugged into a smart plug, which also runs a 20 W router."""

    def known_series(self, loads, start, end, each=None):
        from wattson.allocate import StepSeries

        pts, t = [], start
        while t < end:
            pts.append((t, 20 + lamp_watts(t)))
            t += timedelta(seconds=30)
        series = StepSeries(pts)
        if each is not None:
            each["sensor.bar_1_power"] = series
        return {"garden": series}


class FakeWeb:
    def __init__(self):
        self.put_calls = {}

    def put(self, name, value):
        self.put_calls[name] = value


class FakeDevices:
    def loads(self):
        from wattson.config import KnownLoad

        return [KnownLoad("sensor.bar_1_power", "garden")]

    def labels(self):
        return {"garden": "Garden"}

    def feeds(self):
        return {"light.lamp": {"plug": "sensor.bar_1_power", "category": "garden", "plug_name": "Bar 1"}}

    def rooms(self):
        return {"light.lamp": "Garden"}

    def signals(self):
        return {}

    def upses(self):
        return []


def test_a_lamp_on_a_measured_plug_is_learned_there_and_counted_once(tmp_path):
    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path, switched_loads=[SwitchedLoad("light.*")])
    ledger = Ledger(tmp_path / "state.json", UTC)
    pub, web = FakePub(), FakeWeb()
    with mock.patch.object(main, "datetime", SimpleNamespace(now=lambda tz=None: NOW)):
        main.cycle(
            s,
            FakeOctopus(),
            PluggedHA(),
            ledger,
            pub,
            Rates(s.tariff, UTC),
            main.Buffer(),
            Ambient(UTC, 51.5, -0.13),
            devices=FakeDevices(),
            web=web,
        )
    assert len(ledger.state.plug_steps) >= 4
    live = web.put_calls["live"]
    assert live["devices"]["sensor.bar_1_power"] == pytest.approx(20, abs=1)  # the lamp is off at 20:00
    assert live["total_w"] == pytest.approx(300, abs=1)
    lamp = ledger.state.lights["light.lamp"]
    assert lamp["watts"] == pytest.approx(60, abs=1)
    assert lamp["source"] == "plug" and lamp["plug"] == "Bar 1" and lamp["room"] == "Garden"
    # The meter, fitted as if there were no plug, comes to the same figure: a check on learning from the meter.
    assert lamp["meter_watts"] == pytest.approx(60, abs=1)
    assert lamp["n"] >= 4 and lamp["pm"] < 2
    day = pub.day
    # The plug's reading holds the lamp, so Lighting doesn't count it again.
    assert day.kwh.get("lighting", 0) == pytest.approx(0, abs=1e-3)
    assert day.kwh["garden"] > 0.06 * 0.5 * 9  # the lamp, and the router on the same plug
    assert day.switches["light.lamp"]["starts"] == 9


class TvHA(FakeHA):
    """No lights: a TV that Home Assistant says is playing, and nothing measures."""

    def switched_entities(self, loads):
        return {}

    def on_off_history(self, ids, start, end):
        ch = [(start, False)]
        for a, b in LAMP_ON:
            ch += [(a, True), (b, False)]
        return {"media_player.tv": ch} if "media_player.tv" in ids else {}


class TvDevices(FakeDevices):
    def loads(self):
        return []

    def labels(self):
        return {}

    def feeds(self):
        return {}

    def rooms(self):
        return {}

    def signals(self):
        return {"media_player.tv": {"name": "Living room TV", "category": "entertainment"}}


def test_a_linked_tv_is_learned_from_the_meter_and_counted_in_its_category(tmp_path):
    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path, switched_loads=[SwitchedLoad("light.*")])
    ledger = Ledger(tmp_path / "state.json", UTC)
    pub, web = FakePub(), FakeWeb()
    with mock.patch.object(main, "datetime", SimpleNamespace(now=lambda tz=None: NOW)):
        main.cycle(
            s,
            FakeOctopus(),
            TvHA(),
            ledger,
            pub,
            Rates(s.tariff, UTC),
            main.Buffer(),
            Ambient(UTC, 51.5, -0.13),
            devices=TvDevices(),
            web=web,
        )
    tv = ledger.state.lights["media_player.tv"]
    assert tv["watts"] == pytest.approx(60, abs=1)
    assert tv["source"] == "learned" and tv["signal"] and tv["counted_in"] == "entertainment"
    assert tv["name"] == "Living room TV"
    assert tv["n"] >= 4 and tv["pm"] < 2
    day = pub.day
    assert day.kwh["entertainment"] == pytest.approx(0.06 * 0.5 * 9, rel=0.05)
    assert day.kwh.get("lighting", 0) == pytest.approx(0, abs=1e-3)
    assert "entertainment" in web.put_calls["live"]["power"]
    assert "media_player.tv" not in pub.insights["lights_on"][1]["lights"]  # a TV isn't a light


def test_a_computer_on_the_network_is_read_further_out_than_a_light():
    # The router saw the computer two minutes after it started and let it go three minutes after it stopped.
    t0 = NOW - timedelta(hours=1)
    on, off = t0 + timedelta(minutes=20), t0 + timedelta(minutes=40)
    samples, t = [], t0
    while t < NOW:
        samples.append(Sample(t, 300 + (150 if on - timedelta(minutes=2) <= t < off - timedelta(minutes=3) else 0)))
        t += timedelta(seconds=10)
    seen = {"device_tracker.pc": [(t0, False), (on, True), (off, False)]}
    near = main.switches.steps(samples, seen, None, NOW)
    far = main.switches.steps(samples, seen, None, NOW, main.TRACKER_SIDE)
    assert [o["w"] for o in near] == [0, 0]  # too close: the change happened before the router noticed
    assert [o["w"] for o in far] == [150, -150]
