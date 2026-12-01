from datetime import UTC, datetime, timedelta

from wattson.config import Rules
from wattson.detect import classify, find_events, kettle_boils
from wattson.models import Sample

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)  # a Monday, midday (GMT)


def signal(segments, base=400.0, start=T0):
    """Build 10-second samples from (seconds, extra_watts) segments on top of a flat base."""
    out, t = [], start
    for seconds, extra in segments:
        for _ in range(int(seconds // 10)):
            out.append(Sample(t, base + extra))
            t += timedelta(seconds=10)
    return out


def test_kettle_detected_alone():
    s = signal([(300, 0), (150, 2500), (300, 0)])
    events = classify(find_events(s, 600), Rules(), UTC)
    assert [e.category for e in events] == ["kettle"]
    assert 140 <= events[0].seconds <= 160
    assert kettle_boils(events) == 1


def test_oven_cycling_is_cooking_not_kettle():
    # A 2.45 kW element switching on for 60 s every 3 minutes looks like a kettle each time,
    # but the repeating rhythm marks it as an oven or hob.
    segs = [(120, 0)]
    for _ in range(6):
        segs += [(60, 2450), (120, 0)]
    events = classify(find_events(signal(segs), 600), Rules(), UTC)
    assert events and all(e.category == "cooking" for e in events)


def test_lower_power_element_is_not_kettle():
    s = signal([(300, 0), (120, 2350), (300, 0)])
    events = classify(find_events(s, 600), Rules(), UTC)
    assert events[0].category == "cooking"


def test_ev_charge():
    s = signal([(300, 0), (3600, 7300), (300, 0)])
    events = classify(find_events(s, 600), Rules(), UTC)
    assert events[0].category == "ev"
    assert abs(events[0].kwh - 7.3) < 0.1


def test_late_night_load():
    s = signal([(300, 0), (660, 2500), (300, 0)], start=datetime(2026, 1, 5, 22, 30, tzinfo=UTC))
    events = classify(find_events(s, 600), Rules(), UTC)
    assert events[0].category == "late_night"


def test_small_bumps_ignored():
    s = signal([(300, 0), (300, 120), (300, 0)])
    assert find_events(s, 600) == []


def test_gap_in_readings_ends_event():
    s = signal([(120, 0), (60, 2500)]) + signal([(60, 2500), (120, 0)], start=T0 + timedelta(minutes=10))
    events = find_events(s, 600)
    assert all(e.seconds <= 90 for e in events)
