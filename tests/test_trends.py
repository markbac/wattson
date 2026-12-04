import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from wattson.config import BASE_CATEGORIES, Tariff
from wattson.devices import DeviceStore, over_time
from wattson.ledger import Day
from wattson.tariff import Rates
from wattson.timeline import Timeline
from wattson.views import category_trend

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)  # summer, so local days start at 23:00 UTC
PLUG = {"entity": "sensor.plug", "unit": "W"}
UPS = {"entity": "sensor.ups", "unit": "%", "full_w": 500.0}


def test_device_days_are_local_and_leave_out_days_with_gaps():
    first = datetime(2026, 7, 1, 23, 0, tzinfo=UTC)  # midnight on the 2nd
    means = {first + timedelta(hours=i): 100.0 for i in range(24 * 18 + 13)}
    for h in range(5):
        del means[datetime(2026, 7, 10, 6 + h, tzinfo=UTC)]
    prices = {t: 10.0 for t in means}
    out = over_time(
        [PLUG, UPS], {"sensor.plug": means, "sensor.ups": means}, prices, Rates(Tariff(), LONDON, []), NOW, LONDON
    )
    days = {d: (k, p) for d, k, p in out["days"]["sensor.plug"]}
    assert min(days) == "2026-07-02" and max(days) == "2026-07-19"  # today isn't over
    assert "2026-07-10" not in days and len(days) == 17
    assert days["2026-07-05"] == (2.4, 0.24)
    assert out["days"]["sensor.ups"][0] == ["2026-07-02", 12.0, 1.2]  # 100% of 500 W
    hours = out["hours"]["sensor.plug"]
    assert len(hours) == 24 * 7 and hours[0] == ["2026-07-13T13", 0.1, 0.01]


def test_a_new_device_has_hours_before_it_has_days(tmp_path):
    means = {"sensor.plug": {NOW - timedelta(hours=h): 50.0 for h in (1, 2)}}
    trend = over_time([PLUG, UPS], means, {}, Rates(Tariff(), LONDON, []), NOW, LONDON)
    assert trend["days"] == {} and list(trend["hours"]) == ["sensor.plug"]
    s = DeviceStore(tmp_path / "devices.json", [], BASE_CATEGORIES)
    assert s.view()["trend"] == {"days": {}, "hours": {}}
    s.set_found([], {}, trend)
    assert s.view()["trend"] == trend


def test_categories_by_day_and_by_hour(tmp_path):
    n = [30] * 288
    n[12:18] = [0] * 6  # half of 01:00 is missing
    n[24] = 0  # and five minutes of 02:00
    kettle = [0.0] * 288
    kettle[36:42] = [1200.0] * 6
    price = [10.0] * 48
    price[7] = 30.0
    rec = {
        "day": "2026-07-19",
        "n": n,
        "w": {"always_on": [200.0] * 288, "kettle": kettle},
        "price": price,
        "events": [],
    }
    (tmp_path / "2026-07-19.json").write_text(json.dumps(rec))
    days = [
        Day("2026-07-18", kwh={"kettle": 1.0}, pence={"kettle": 35.0}, samples=4000),
        Day("2026-07-19", kwh={"always_on": 4.8, "kettle": 0.6}, pence={"always_on": 48.0}, samples=8600),
    ]
    out = category_trend(days, Timeline(tmp_path, LONDON))
    assert out["days"] == [
        {"d": "2026-07-19", "kwh": {"always_on": 4.8, "kettle": 0.6}, "gbp": {"always_on": 0.48, "kettle": 0.0}}
    ]
    hours = {x["d"][-2:]: x for x in out["hours"]}
    assert len(hours) == 23 and "01" not in hours
    assert hours["02"]["kwh"]["always_on"] == 0.2
    assert hours["03"]["kwh"]["kettle"] == 0.6
    assert hours["03"]["gbp"] == {"always_on": pytest.approx(0.04), "kettle": pytest.approx(0.06)}


def test_no_record_yet(tmp_path):
    assert category_trend([], Timeline(tmp_path / "none", LONDON)) == {"days": [], "hours": []}
    assert category_trend([], None) == {"days": [], "hours": []}
