import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from wattson import switches
from wattson.allocate import StepSeries, run
from wattson.config import Rules, SwitchedLoad
from wattson.homeassistant import HomeAssistant
from wattson.models import Sample

T0 = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)


def meter(hours, loads, base=350.0, noise=8.0, seed=1):
    """10-second readings: base load, noise, plus each load's watts while its intervals are on."""
    rnd = random.Random(seed)
    out = []
    for i in range(int(hours * 360)):
        t = T0 + timedelta(seconds=10 * i)
        w = base + rnd.gauss(0, noise)
        for watts, spans in loads:
            w += sum(watts for a, b in spans if a <= t < b)
        out.append(Sample(t, w))
    return out


def m(minutes):
    return T0 + timedelta(minutes=minutes)


def changes(spans):
    out = [(T0 - timedelta(hours=1), False)]
    for a, b in spans:
        out += [(a, True), (b, False)]
    return out


def test_intervals_close_at_end_and_ignore_repeats():
    ch = [(m(0), False), (m(5), True), (m(6), True), (m(10), False), (m(20), True)]
    assert switches.intervals(ch, m(30)) == [(m(5), m(10)), (m(20), m(30))]
    assert switches.transitions(ch) == [(m(5), True), (m(10), False), (m(20), True)]


def test_wattage_is_learned_from_isolated_switchings():
    kitchen = [(m(10), m(40)), (m(60), m(90)), (m(120), m(125))]
    hall = [(m(20), m(70))]
    samples = meter(3, [(60, kitchen), (9, hall)])
    store = {}
    switches.remember(
        store, switches.steps(samples, {"light.kitchen": changes(kitchen), "light.hall": changes(hall)}, None, m(180))
    )
    assert len(store["light.kitchen"]) == 6
    assert switches.estimate(store, "light.kitchen") == pytest.approx(60, abs=6)
    assert switches.estimate(store, "light.hall") is None  # only two steps so far


def test_simultaneous_switchings_are_not_learned():
    a = [(m(10), m(40))]
    b = [(m(10) + timedelta(seconds=20), m(70))]
    samples = meter(2, [(60, a), (40, b)])
    got = switches.steps(samples, {"light.a": changes(a), "light.b": changes(b)}, None, m(120))
    assert len(got["light.a"]) == 1  # only the lone switch-off at 40 min
    assert got["light.a"][0] == pytest.approx(60, abs=10)


def test_steps_are_counted_once_across_polls():
    spans = [(m(10), m(40))]
    samples = meter(1, [(60, spans)])
    assert len(switches.steps(samples, {"l": changes(spans)}, m(20), m(60))["l"]) == 1


def test_learned_lighting_is_taken_out_of_the_signal():
    spans = [(m(10), m(40)), (m(60), m(100))]
    samples = meter(2, [(60, spans)], noise=0)
    pts = switches.category_series({"light.a": spans}, {"light.a": 60.0}, {"light.a": "lighting"})
    allocs, _, _ = run(samples, {"lighting": StepSeries(pts["lighting"])}, None, Rules(), UTC)
    lighting = sum(a.parts.get("lighting", 0) for a in allocs) * 10 / 3.6e6
    assert lighting == pytest.approx(0.060 * 70 / 60, rel=0.01)
    assert sum(a.parts["background"] + a.parts["unidentified"] for a in allocs) < 1


def test_home_assistant_finds_matching_entities_but_not_groups():
    states = [
        {"entity_id": "light.kitchen", "state": "on", "attributes": {}},
        {"entity_id": "light.downstairs", "state": "on", "attributes": {"entity_id": ["light.kitchen"]}},
        {"entity_id": "switch.porch", "state": "off", "attributes": {}},
        {"entity_id": "sensor.power", "state": "1", "attributes": {}},
    ]
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=states)))
    ha = HomeAssistant("http://ha", "t", client=c)
    rules = [SwitchedLoad("light.*"), SwitchedLoad("switch.porch", "outdoor", 40)]
    found = ha.switched_entities(rules)
    assert {k: v.category for k, v in found.items()} == {"light.kitchen": "lighting", "switch.porch": "outdoor"}
