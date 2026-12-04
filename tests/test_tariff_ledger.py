from datetime import UTC, datetime, timedelta

import pytest

from wattson.config import Tariff
from wattson.ledger import Ledger
from wattson.models import Allocation, Event
from wattson.tariff import Rates, product_code


def test_product_code():
    assert product_code("E-1R-INTELLI-VAR-24-10-29-G") == "INTELLI-VAR-24-10-29"


def test_fallback_offpeak_window_wraps_midnight():
    r = Rates(Tariff(), UTC)
    assert r.pence(datetime(2026, 1, 5, 23, 45, tzinfo=UTC)) == 6.6
    assert r.pence(datetime(2026, 1, 6, 5, 0, tzinfo=UTC)) == 6.6
    assert r.pence(datetime(2026, 1, 6, 5, 30, tzinfo=UTC)) == 35.85
    assert r.pence(datetime(2026, 1, 6, 12, 0, tzinfo=UTC)) == 35.85


def test_published_periods_win_over_fallback():
    t = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
    r = Rates(Tariff(), UTC, [(t - timedelta(hours=1), t + timedelta(hours=1), 20.0)])
    assert r.pence(t) == 20.0
    assert r.pence(t + timedelta(hours=2)) == 35.85


def test_ledger_accumulates_once_and_rolls_day(tmp_path):
    ledger = Ledger(tmp_path / "state.json", UTC)
    rates = Rates(Tariff(), UTC)
    t = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
    allocs = [Allocation(t + timedelta(seconds=10 * i), 3600, {"ev": 3600}) for i in range(360)]  # 1 h at 3.6 kW
    assert ledger.add(allocs, [], rates) == 360
    assert ledger.add(allocs, [], rates) == 0  # already counted
    day = ledger.state.today
    assert day.kwh["ev"] == pytest.approx(3.6)
    assert day.ev_peak_kwh == pytest.approx(3.6)
    assert day.pence["ev"] == pytest.approx(3.6 * 35.85)

    ledger.add([Allocation(datetime(2026, 1, 7, 0, 5, tzinfo=UTC), 400, {"always_on": 400})], [], rates)
    assert ledger.state.today.day == "2026-01-07"
    assert ledger.state.yesterday.day == "2026-01-06"

    ledger.save()
    again = Ledger(tmp_path / "state.json", UTC)
    assert again.state.yesterday.kwh["ev"] == pytest.approx(3.6)


def test_skipped_readings_are_covered_by_the_next_one(tmp_path):
    rates = Rates(Tariff(), UTC)
    t = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
    full = [Allocation(t + timedelta(seconds=10 * i), 3600, {"ev": 3600}) for i in range(361)]
    gappy = [a for i, a in enumerate(full) if i % 30 != 7]
    ledger = Ledger(tmp_path / "s.json", UTC)
    # The gap can also fall between two polls, with a restart in between.
    ledger.add(gappy[:7], [], rates)
    ledger.save()
    ledger = Ledger(tmp_path / "s.json", UTC)
    ledger.add(gappy[7:], [], rates)
    day = ledger.state.today
    assert day.kwh["ev"] == pytest.approx(3.61)
    assert day.pence["ev"] == pytest.approx(3.61 * 35.85)
    assert sum(day.hourly_kwh) == pytest.approx(3.61)


def test_long_gaps_are_not_filled(tmp_path):
    ledger = Ledger(tmp_path / "s.json", UTC)
    t = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
    for at in (t, t + timedelta(minutes=30)):
        ledger.add([Allocation(at, 3600, {"ev": 3600})], [], Rates(Tariff(), UTC))
    assert ledger.state.today.kwh["ev"] == pytest.approx(0.02)


def test_kettle_counted_once(tmp_path):
    ledger = Ledger(tmp_path / "s.json", UTC)
    t = datetime(2026, 1, 6, 7, 0, tzinfo=UTC)
    e = Event(t, t + timedelta(minutes=2), 2500, "kettle")
    ledger.add([Allocation(t, 2900, {"kettle": 2500, "always_on": 400})], [e], Rates(Tariff(), UTC))
    ledger.add([], [e], Rates(Tariff(), UTC))
    assert len(ledger.state.today.kettle_starts) == 1


def test_cooking_session_is_one_growing_entry(tmp_path):
    ledger = Ledger(tmp_path / "s.json", UTC)
    rates = Rates(Tariff(), UTC)
    t = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
    boil = Event(t - timedelta(hours=3), t - timedelta(hours=3) + timedelta(minutes=2), 2500, "kettle")
    bursts = [
        Event(t + timedelta(minutes=3 * i), t + timedelta(minutes=3 * i + 1), 2300, "cooking", "oven", t)
        for i in range(6)
    ]
    # The first burst was taken for a single load before the rest of the session was seen.
    ledger.add([], [boil, Event(bursts[0].start, bursts[0].end, 2300, "cooking")], rates)
    for seen in (3, 6, 6):
        ledger.add([], bursts[:seen], rates, relist_from=t - timedelta(hours=1))
    kettle, oven = ledger.state.today.events
    assert kettle["category"] == "kettle"  # before relist_from, so left alone
    assert oven == {
        "start": t.isoformat(),
        "minutes": 16.0,
        "watts": 2300,
        "category": "cooking",
        "kwh": 0.23,
        "appliance": "oven",
        "bursts": 6,
    }


def test_old_events_never_roll_the_day_back(tmp_path):
    ledger = Ledger(tmp_path / "s.json", UTC)
    rates = Rates(Tariff(), UTC)
    today = datetime(2026, 1, 7, 0, 10, tzinfo=UTC)
    ledger.add([Allocation(today, 400, {"always_on": 400})], [], rates)
    # An event from just before midnight arrives in the context window afterwards.
    late = datetime(2026, 1, 6, 23, 50, tzinfo=UTC)
    ledger.add([], [Event(late, late + timedelta(minutes=2), 2500, "kettle")], rates)
    old = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
    ledger.add([], [Event(old, old + timedelta(minutes=2), 2500, "kettle")], rates)
    assert ledger.state.today.day == "2026-01-07"
    assert ledger.state.today.kwh["always_on"] > 0
