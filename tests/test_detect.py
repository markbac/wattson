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


def kinds(segments, **kw):
    events = classify(find_events(signal(segments, **kw), 600), Rules(), UTC)
    return [(e.category, e.appliance) for e in events], events


def test_one_cup_is_still_a_kettle():
    for seconds, watts in ((40, 2480), (120, 2350)):
        assert kinds([(300, 0), (seconds, watts), (300, 0)])[0] == [("kettle", None)]


def test_oven_preheat_and_cycles_are_one_session():
    segs = [(300, 0), (510, 2250)] + [(110, 0), (70, 2320)] * 6 + [(600, 0)]
    found, events = kinds(segs)
    assert found == [("cooking", "oven")] * 7
    assert {e.session for e in events} == {events[0].start}


def test_simmering_hob_is_one_session():
    found, events = kinds([(300, 0)] + [(10, 1080), (30, 0)] * 30 + [(600, 0)])
    assert found == [("cooking", "hob")] * 30
    assert len({e.session for e in events}) == 1


def test_microwave_runs():
    assert kinds([(300, 0), (120, 1500), (600, 0)])[0] == [("cooking", "microwave")]
    assert set(kinds([(300, 0), (150, 1750), (40, 0), (150, 1400), (40, 0), (50, 1400), (600, 0)])[0]) == {
        ("cooking", "microwave")
    }


def test_kettle_boiled_while_the_oven_is_on():
    cycle = [(110, 0), (70, 2200)]
    found, _ = kinds([(300, 0), (400, 2200)] + cycle * 4 + [(100, 0), (180, 2650), (100, 0)] + cycle[1:] + cycle * 3)
    assert found.count(("kettle", None)) == 1
    assert found.count(("cooking", "oven")) == len(found) - 1


def test_blips_and_long_single_loads_are_not_cooking():
    assert kinds([(300, 0), (10, 1500), (600, 0)])[0] == [(None, None)]
    assert kinds([(300, 0), (1800, 2200), (600, 0)])[0] == [(None, None)]


def test_night_time_cycling_is_a_heater_not_cooking():
    segs = [(300, 0)] + [(60, 1200), (120, 0)] * 6
    assert kinds(segs, start=datetime(2026, 1, 5, 2, 0, tzinfo=UTC))[0] == [("heating", None)] * 6


def test_night_time_cycling_too_big_for_a_heater_is_left_alone():
    segs = [(300, 0)] + [(60, 2200), (120, 0)] * 6
    assert kinds(segs, start=datetime(2026, 1, 5, 2, 0, tzinfo=UTC))[0] == [(None, None)] * 6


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


def test_small_heater_holding_a_temperature_is_a_heater_not_cooking():
    # About 1.1 kW for a few minutes, then 50 s on and 50 s off: too small for an oven, too regular for a microwave.
    found, events = kinds([(300, 0), (240, 1100)] + [(50, 0), (50, 1100)] * 8 + [(600, 0)])
    assert found == [("heating", None)] * 9
    assert {e.session for e in events} == {events[0].start}  # one entry in the list


def test_an_oil_radiator_left_on_overnight_is_a_heater():
    # 45 s on every 4 minutes at 3 in the morning, outside cooking hours.
    found, _ = kinds([(300, 0)] + [(45, 1100), (195, 0)] * 10, start=T0.replace(hour=3))
    assert found == [("heating", None)] * 10


def test_kettle_boiled_while_the_small_heater_is_on():
    cycles = [(50, 0), (50, 1100)] * 5
    found, _ = kinds([(300, 0), *cycles, (50, 0), (100, 2500), *cycles, (600, 0)])
    assert found.count(("kettle", None)) == 1
    assert found.count(("heating", None)) == len(found) - 1 == 10


def floor_heating(**kw):
    from wattson.config import ScheduledLoad

    return ScheduledLoad("Bathroom floor heating", 505, ["05:51-07:51", "16:51-21:51"], **kw)


def test_scheduled_load_found_at_its_times():
    from wattson.detect import scheduled_events

    day = datetime(2026, 1, 5, 5, 0, tzinfo=UTC)
    # On at 05:52, off at 07:50, with a kettle boiling in the middle.
    s = signal([(52 * 60, 0), (40 * 60, 505), (150, 3005), (78 * 60 - 150, 505), (30 * 60, 0)], start=day)
    events = scheduled_events(s, [floor_heating()], UTC)
    assert len(events) == 1
    e = events[0]
    assert (e.category, e.appliance, e.watts) == ("heating", "Bathroom floor heating", 505)
    assert e.start == day + timedelta(minutes=52) and e.end == day + timedelta(minutes=170)


def test_scheduled_load_not_running_is_not_counted():
    from wattson.detect import scheduled_events

    s = signal([(4 * 3600, 0)], start=datetime(2026, 1, 5, 5, 0, tzinfo=UTC))
    assert scheduled_events(s, [floor_heating()], UTC) == []


def test_scheduled_load_hidden_switch_off_uses_the_timer():
    from wattson.detect import scheduled_events

    day = datetime(2026, 1, 5, 16, 0, tzinfo=UTC)
    # Something else of the same size goes on as the heating goes off, so no fall is seen at 21:51.
    s = signal([(51 * 60, 0), (6 * 3600, 505)], start=day)
    events = scheduled_events(s, [floor_heating()], UTC)
    assert [(e.start, e.end) for e in events] == [(day + timedelta(minutes=51), day + timedelta(hours=5, minutes=51))]


def test_scheduled_load_still_on_ends_at_the_newest_reading():
    from wattson.detect import scheduled_events

    day = datetime(2026, 1, 5, 16, 0, tzinfo=UTC)
    s = signal([(51 * 60, 0), (3600, 505)], start=day)
    (e,) = scheduled_events(s, [floor_heating()], UTC)
    assert e.end == s[-1].at + timedelta(seconds=10)


def test_scheduled_load_allocated_as_heating():
    from wattson.allocate import run

    day = datetime(2026, 1, 5, 5, 0, tzinfo=UTC)
    s = signal([(52 * 60, 0), (118 * 60, 505), (30 * 60, 0)], start=day)
    allocations, _, _ = run(s, {}, 400, Rules(scheduled=[floor_heating()]), UTC)
    mid = allocations[len(allocations) // 2]
    assert mid.parts["heating"] == 505 and mid.parts["always_on"] == 400


def test_scheduled_load_badly_written_times():
    import pytest

    from wattson.config import ScheduledLoad

    with pytest.raises(SystemExit):
        ScheduledLoad("x", 500, ["7am-8am"])


def test_washer_heating_named_after_a_run_starts():
    from wattson.allocate import run

    t0 = datetime(2026, 12, 7, 13, 31, tzinfo=UTC)
    # Fills for 8 minutes, then heats at 2.36 kW for 20 minutes: too long on its own to be cooking.
    s = signal([(480, 0), (1230, 2360), (600, 0)], start=t0)
    _, events, _ = run(s, {}, 400, Rules(), UTC, [(t0, "Washing machine", "laundry")])
    assert [(e.category, e.appliance) for e in events] == [("laundry", "Washing machine")]


def test_heating_long_after_a_wash_starts_is_not_the_washer():
    from wattson.allocate import run

    t0 = datetime(2026, 12, 7, 13, 31, tzinfo=UTC)
    s = signal([(3600, 0), (1230, 2360), (600, 0)], start=t0)
    _, events, _ = run(s, {}, 400, Rules(), UTC, [(t0, "Washing machine", "laundry")])
    assert [e.appliance for e in events] == [None]


def test_run_starts_include_one_still_going():
    from wattson.appliances import starts

    t = datetime(2026, 12, 7, 13, 0, tzinfo=UTC)
    states = [
        (t, "stop"),
        (t + timedelta(minutes=5), "run"),
        (t + timedelta(minutes=6), "unavailable"),
        (t + timedelta(minutes=7), "run"),
        (t + timedelta(hours=1), "stop"),
        (t + timedelta(hours=2), "run"),
    ]
    assert starts(states) == [t + timedelta(minutes=5), t + timedelta(hours=2)]
