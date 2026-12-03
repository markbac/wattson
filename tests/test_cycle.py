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

    def known_series(self, loads, start, end):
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
