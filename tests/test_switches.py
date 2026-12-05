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


def learn(hours, lights, seed=1, extra=()):
    """Meter readings for lights given as {entity: (watts, on-spans)}, and the switchings learned from them."""
    samples = meter(hours, [(w, spans) for w, spans in lights.values()] + list(extra), seed=seed)
    history = {eid: changes(spans) for eid, (_, spans) in lights.items()}
    return switches.steps(samples, history, None, m(hours * 60))


def test_wattage_is_learned_from_isolated_switchings():
    kitchen = [(m(10), m(40)), (m(60), m(90)), (m(120), m(125))]
    hall = [(m(20), m(70))]
    store = learn(3, {"light.kitchen": (60, kitchen), "light.hall": (9, hall)})
    est = switches.estimate_all(store)
    assert switches.seen(store) == {"light.kitchen": 6, "light.hall": 2}
    assert est["light.kitchen"] == pytest.approx(60, abs=6)
    assert "light.hall" not in est  # only two switchings so far


def test_lights_that_always_switch_together_share_the_step():
    # Ten lights come on within a few seconds of each other at sunset, and go off together at bedtime.
    lights = {}
    for i in range(10):
        spans = [(m(60 * d + 10) + timedelta(seconds=2 * i), m(60 * d + 40) + timedelta(seconds=i)) for d in range(3)]
        lights[f"light.{i}"] = (10 + 5 * i, spans)  # 10 W to 55 W, 325 W in all
    store = learn(3, lights)
    assert len(store) == 6 and all(len(o["c"]) == 10 for o in store)
    est = switches.estimate_all(store)
    assert set(est) == set(lights)
    assert all(w == pytest.approx(32.5, abs=2) for w in est.values())
    assert sum(est.values()) == pytest.approx(325, abs=10)


def test_different_combinations_tell_lights_apart():
    # A scene switches all three together, but each also gets switched on its own some evenings.
    big, mid, small = [], [], []
    for d in range(4):
        h = 120 * d
        big += [(m(h + 10), m(h + 20))]
        mid += [(m(h + 30), m(h + 40))]
        small += [(m(h + 50), m(h + 60))]
        both = (m(h + 80), m(h + 100))
        big.append(both)
        mid.append((both[0] + timedelta(seconds=3), both[1]))
        small.append((both[0] + timedelta(seconds=5), both[1] + timedelta(seconds=4)))
    est = switches.estimate_all(learn(8, {"light.big": (100, big), "light.mid": (40, mid), "light.small": (8, small)}))
    assert est["light.big"] == pytest.approx(100, abs=4)
    assert est["light.mid"] == pytest.approx(40, abs=4)
    assert est["light.small"] == pytest.approx(8, abs=4)


def test_a_switching_spoiled_by_another_appliance_is_dropped():
    spans = [(m(10 + 20 * i), m(20 + 20 * i)) for i in range(6)]
    kettle = [(m(10) + timedelta(seconds=15), m(13))]  # switches on just after the light's first switch-on
    store = learn(3, {"light.lamp": (60, spans)}, extra=[(2500, kettle)])
    assert max(o["w"] for o in store) > 2000
    assert switches.estimate_all(store)["light.lamp"] == pytest.approx(60, abs=6)


def test_fixed_wattages_are_taken_out_of_shared_steps():
    a = [(m(10), m(40)), (m(70), m(100)), (m(130), m(160)), (m(190), m(220))]
    b = [(x + timedelta(seconds=5), y + timedelta(seconds=5)) for x, y in a]
    store = learn(4, {"light.a": (60, a), "switch.b": (200, b)})
    assert switches.estimate_all(store, {"switch.b": 200}) == {"light.a": pytest.approx(60, abs=6)}


def test_switchings_too_close_to_another_are_not_learned():
    a = [(m(10), m(40))]
    b = [(m(10) + timedelta(seconds=45), m(70))]  # too far apart to be one switching, too close to measure
    store = learn(2, {"light.a": (60, a), "light.b": (40, b)})
    assert [o["c"] for o in store] == [{"light.a": -1}, {"light.b": -1}]


def test_steps_are_counted_once_across_polls():
    spans = [(m(10), m(40))]
    samples = meter(1, [(60, spans)])
    assert len(switches.steps(samples, {"l": changes(spans)}, m(20), m(60))) == 1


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


def test_going_unavailable_is_not_a_switching():
    ch = [(m(0), False), (m(5), True), (m(10), None), (m(12), True), (m(20), None), (m(30), False), (m(40), True)]
    # It came back off at 30, but nobody knows when it went off, so that isn't a switching either.
    assert switches.transitions(ch) == [(m(5), True), (m(40), True)]


def test_short_unavailable_gaps_leave_a_light_on():
    restart = [(m(0), False), (m(5), True), (m(10), None), (m(12), True), (m(20), False)]
    assert switches.intervals(restart, m(60)) == [(m(5), m(20))]
    wall_switch = [(m(0), True), (m(10), None), (m(40), True), (m(50), None)]
    assert switches.intervals(wall_switch, m(60)) == [(m(0), m(10)), (m(40), m(50))]
    came_back_off = [(m(0), True), (m(5), None), (m(6), False), (m(8), True)]
    assert switches.intervals(came_back_off, m(10)) == [(m(0), m(5)), (m(8), m(10))]


def test_home_assistant_marks_unavailable_and_skips_light_strip_segments():
    def reply(request):
        if request.url.path == "/api/states":
            ids = ["light.strip", "light.strip_segment_001", "light.strip_segment_001_2"]
            return httpx.Response(200, json=[{"entity_id": e, "state": "on", "attributes": {}} for e in ids])
        states = ["on", "unavailable", "unknown", "off"]
        rows = [{"state": s, "last_changed": m(i).isoformat()} for i, s in enumerate(states)]
        rows[0]["entity_id"] = "light.strip"
        return httpx.Response(200, json=[rows])

    ha = HomeAssistant("http://ha", "t", client=httpx.Client(transport=httpx.MockTransport(reply)))
    assert list(ha.switched_entities([SwitchedLoad("light.*")])) == ["light.strip"]
    assert len(ha.switched_entities([SwitchedLoad("light.*", exclude=[])])) == 3
    assert [on for _, on in ha.on_off_history(["light.strip"], m(0), m(9))["light.strip"]] == [True, None, None, False]


def test_a_tv_playing_or_paused_and_a_computer_on_the_network_are_on():
    t = "2026-12-02T18:00:00+00:00"
    rows = [
        [
            {"entity_id": "media_player.tv", "state": s, "last_changed": t}
            for s in ("playing", "paused", "idle", "standby", "unavailable")
        ],
        [{"entity_id": "device_tracker.pc", "state": s, "last_changed": t} for s in ("home", "not_home")],
    ]
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=rows)))
    got = HomeAssistant("http://ha", "t", client).on_off_history(
        ["media_player.tv", "device_tracker.pc"], datetime.now(UTC), datetime.now(UTC)
    )
    assert [on for _, on in got["media_player.tv"]] == [True, True, True, False, None]
    assert [on for _, on in got["device_tracker.pc"]] == [True, False]


def test_a_figure_from_noisy_switchings_is_less_sure():
    rng = random.Random(1)
    steady = [{"c": {"light.a": 1 if k % 2 else -1}, "w": (1 if k % 2 else -1) * 40.0} for k in range(20)]
    noisy = [
        {"c": {"light.b": 1 if k % 2 else -1}, "w": (1 if k % 2 else -1) * (40 + rng.uniform(-12, 12))}
        for k in range(20)
    ]
    d = switches.estimate_detail(steady + noisy)
    assert d["light.a"]["w"] == pytest.approx(40, abs=0.01) and d["light.a"]["pm"] == 0 and d["light.a"]["n"] == 20
    assert d["light.b"]["w"] == pytest.approx(40, abs=4) and 0.5 < d["light.b"]["pm"] < 5
    assert switches.estimate_all(steady + noisy) == {e: x["w"] for e, x in d.items()}
