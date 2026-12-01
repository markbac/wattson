from datetime import UTC, timedelta

import pytest

from wattson.allocate import StepSeries, learn_floor, residual_samples, run
from wattson.config import Rules

from .test_detect import T0, signal


def totals(allocs):
    out = {}
    for a in allocs:
        for k, v in a.parts.items():
            out[k] = out.get(k, 0.0) + v
    return out


def test_parts_always_sum_to_total():
    s = signal([(600, 0), (150, 2500), (600, 80), (300, 0)], base=380)
    allocs, _, _ = run(s, {}, None, Rules(), UTC)
    for a in allocs:
        assert sum(a.parts.values()) == pytest.approx(a.total)
        assert all(v >= -1e-9 for v in a.parts.values())


def test_kettle_energy_goes_to_kettle():
    s = signal([(600, 0), (150, 2500), (600, 0)], base=380)
    allocs, events, floor = run(s, {}, None, Rules(), UTC)
    t = totals(allocs)
    assert floor == pytest.approx(380)
    assert t["kettle"] > 0.9 * 2500 * 15  # 15 samples of ~2.5 kW
    assert t["unidentified"] < 0.1 * t["kettle"]


def test_known_load_is_subtracted_first():
    # Car charger sensor reports 7 kW for the middle hour; it must not be detected as an event.
    s = signal([(600, 0), (3600, 7000), (600, 0)], base=400)
    charger = StepSeries([(T0, 0), (T0 + timedelta(seconds=600), 7000), (T0 + timedelta(seconds=4200), 0)])
    allocs, events, _ = run(s, {"ev": charger}, None, Rules(), UTC)
    assert not [e for e in events if e.category == "ev"]
    assert totals(allocs)["ev"] == pytest.approx(7000 * 360)


def test_residual_never_negative():
    s = signal([(60, 0)], base=100)
    plug = StepSeries([(T0, 500)])
    assert all(x.watts == 0 for x in residual_samples(s, {"fridge": plug}))


def test_learn_floor_uses_low_percentile():
    s = signal([(3000, 0), (20, -50)], base=400)
    assert learn_floor(s) == pytest.approx(400)


def test_fixed_floor_respected():
    s = signal([(600, 100)], base=300)
    allocs, _, floor = run(s, {}, 250.0, Rules(), UTC)
    assert floor == 250
    assert totals(allocs)["always_on"] == pytest.approx(250 * 60)


def test_load_already_running_when_window_opens_is_still_detected():
    # The window starts halfway through a car charge, as happens on every poll during a long charge.
    s = signal([(1800, 7300), (300, 0)], base=400)
    allocs, events, _ = run(s, {}, 400.0, Rules(), UTC)
    assert events[0].category == "ev"
    assert totals(allocs)["ev"] == pytest.approx(7300 * 180, rel=0.02)
    assert totals(allocs)["background"] < 1000
