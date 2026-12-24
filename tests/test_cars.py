from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from wattson import house, views
from wattson.cars import CarLog, Session, charges, match, read_sessions
from wattson.config import House, Settings, Tariff
from wattson.meter import MeterStore
from wattson.octopus import HalfHour
from wattson.tariff import Rates

HALF = timedelta(minutes=30)
T = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)


def at(hours: float) -> datetime:
    return T + timedelta(hours=hours)


def stay(a: float, b: float, car: str) -> Session:
    return Session(at(a), at(b), car)


def ev(hours: float, kwh: float = 3.0, pence: float = 21.0) -> HalfHour:
    return HalfHour(at(hours), kwh + 0.2, pence + 5, 1.0, kwh, pence)


def raw(a: float, b: float | None, car: str | None, **more) -> dict:
    return {"start_ts": at(a).timestamp(), "end_ts": b and at(b).timestamp(), "car": car, "kind": "home", **more}


def test_reads_home_sessions_with_a_known_car():
    got = read_sessions(
        {
            "sessions": [
                raw(5, None, "Blue", last_seen=at(6).timestamp()),  # still plugged in
                raw(1, 2, "Red"),
                raw(3, 4, None),
                raw(7, 8, "Red", kind="away"),
                raw(9, None, "Red"),
            ]
        }
    )
    assert got == [stay(5, 6, "Blue"), stay(1, 2, "Red")]


def test_half_hours_go_to_the_car_plugged_in_for_longer():
    sessions = [stay(0.1, 1.1, "Red"), stay(1.2, 3, "Blue")]
    got = match([ev(2.5), ev(0), ev(1), ev(5), HalfHour(at(0.5), 1.0, 7.0)], sessions)
    assert {t: s.car for t, s in got.items()} == {at(0): "Red", at(1): "Blue", at(2.5): "Blue"}


def test_charges_add_up_to_what_was_billed():
    rows = [ev(0), ev(0.5), ev(4, 2.0, 60.0)]
    sessions = [stay(0, 1, "Red"), stay(2, 3, "Blue"), stay(3.5, 5, "Blue")]
    got = charges(rows, match(rows, sessions))
    assert [(c["car"], c["kwh"], c["gbp"]) for c in got] == [("Red", 6.0, 0.42), ("Blue", 2.0, 0.6)]


def test_sessions_are_kept_and_corrected(tmp_path):
    asked = []
    answers = [[raw(1, 2, "Red"), raw(3, None, "Red", last_seen=at(4).timestamp())], [raw(3, 5, "Blue")]]

    def answer(req):
        asked.append(req.url.params["days"])
        return (
            httpx.Response(200, json={"sessions": answers[len(asked) - 1]}) if len(asked) < 3 else httpx.Response(500)
        )

    log = CarLog(tmp_path / "cars.json", "http://cars.test/", httpx.Client(transport=httpx.MockTransport(answer)))
    log.refresh()
    log.refresh()
    assert asked == ["400", "7"]
    assert log.sessions == [stay(1, 2, "Red"), stay(3, 5, "Blue")]
    with pytest.raises(httpx.HTTPStatusError):
        log.refresh()
    assert CarLog(tmp_path / "cars.json", "http://cars.test").sessions == log.sessions


def insights(tmp_path, url):
    class Stats:
        means, changes = {}, {}

    s = Settings("k", "A", "http://ha", "t", "m", state_dir=tmp_path, house=House(car_sessions=url))
    h = house.HouseInsights(s, MeterStore(tmp_path / "m.json", UTC), Stats(), Rates(Tariff(), UTC))
    rows = [ev(i / 2) if i in (2, 3, 10) else HalfHour(at(i / 2), 0.2, 5.0, 1.0) for i in range(48)]
    h.meter.rows["electricity"] = {r.at: r for r in rows}
    return h


def test_days_are_split_by_car(tmp_path):
    h = insights(tmp_path, "http://cars.test")
    h.cars._sessions = {s.start: s for s in [stay(0.5, 2, "Red")]}
    out = views.history(h, {}, [], at(60))
    (day,) = out["days"]
    assert day["d"] == date(2026, 3, 2).isoformat()
    assert day["e"]["ev"] == 9.0
    assert day["e"]["cars"] == {"Red": [6.0, 0.42]}  # the third half hour had no session
    assert out["cars"]["since"] == "2026-03-02"
    assert [c["car"] for c in out["cars"]["charges"]] == ["Red"]


def test_without_a_charging_app_nothing_changes(tmp_path):
    out = views.history(insights(tmp_path, None), {}, [], at(60))
    assert out["cars"] is None
    assert "cars" not in out["days"][0]["e"]


def test_the_address_must_be_a_web_address():
    with pytest.raises(SystemExit):
        House(car_sessions="10.0.0.1:8095")
