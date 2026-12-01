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


def test_kettle_counted_once(tmp_path):
    ledger = Ledger(tmp_path / "s.json", UTC)
    t = datetime(2026, 1, 6, 7, 0, tzinfo=UTC)
    e = Event(t, t + timedelta(minutes=2), 2500, "kettle")
    ledger.add([Allocation(t, 2900, {"kettle": 2500, "always_on": 400})], [e], Rates(Tariff(), UTC))
    ledger.add([], [e], Rates(Tariff(), UTC))
    assert len(ledger.state.today.kettle_starts) == 1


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
