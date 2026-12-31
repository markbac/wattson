import gzip
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from importlib.resources import files
from unittest import mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from wattson import __version__, views
from wattson.ambient import Ambient
from wattson.config import DashboardConfig, House, Settings, Tariff
from wattson.hastats import HAStats
from wattson.house import HouseInsights
from wattson.ledger import Day, Ledger
from wattson.meter import MeterDay, MeterStore
from wattson.models import Allocation, Sample
from wattson.octopus import HalfHour
from wattson.replay import load_samples, replay
from wattson.tariff import Rates
from wattson.tempest import TempestListener
from wattson.timeline import BINS, Timeline
from wattson.web import Dashboard

LONDON = ZoneInfo("Europe/London")
HALF = timedelta(minutes=30)
HOUR = timedelta(hours=1)
START = date(2026, 9, 1)


def elec_rows(days=90, house=0.5, car=3.5):
    """Cheap with the car charging from midnight to 05:30, then full price."""
    rows = []
    t0 = datetime.combine(START, time(), UTC)
    for i in range(days * 48):
        t = t0 + i * HALF
        cheap = t.hour < 5 or (t.hour == 5 and t.minute == 0)
        ev = car if cheap and i // 48 % 3 == 0 else 0.0
        p = 6.6 if cheap else 35.85
        rows.append(HalfHour(t, house + ev, (house + ev) * p, 0.93, ev, ev * p))
    return rows


def meter_days(rows):
    by_day = {}
    for r in rows:
        by_day.setdefault(r.at.date(), []).append(r)
    return [MeterDay(d, r, len(r) == 48) for d, r in by_day.items()]


@pytest.fixture
def home(tmp_path):
    s = Settings(
        "k", "A", "http://ha", "t", "m", timezone="UTC", state_dir=tmp_path,
        house=House("sensor.out", rooms={"Hall": "sensor.hall"}, carbon_intensity="sensor.co2"),
    )  # fmt: skip
    meter = MeterStore(tmp_path / "meter.json", UTC)
    rows = elec_rows()
    meter.rows["electricity"] = {r.at: r for r in rows}
    temps = {r.at: 2.0 + (r.at.timetuple().tm_yday * 7) % 18 for r in rows if r.at.minute == 0}
    meter.rows["gas"] = {
        r.at: HalfHour(r.at, g := (18 + 10 * max(0.0, 13 - temps[r.at.replace(minute=0)])) / 48, g * 8, 0.6)
        for r in rows
    }
    stats = HAStats("http://ha", "t", httpx.Client())
    stats.means = {
        "sensor.out": temps,
        "sensor.hall": dict.fromkeys(temps, 18.0),
        "sensor.co2": dict.fromkeys(temps, 200.0),
    }
    h = HouseInsights(s, meter, stats, Rates(Tariff(), UTC), 51.5, -0.1)
    return h, datetime.combine(START + timedelta(days=90), time(12), UTC)


def test_history_is_plain_data_with_findings_for_every_part(home):
    h, now = home
    ins = h.insights([], now)
    out = views.history(h, ins, [], now)
    json.dumps(out, allow_nan=False)
    assert len(out["days"]) == 90
    d = out["days"][0]
    assert d["e"]["ev"] == pytest.approx(11 * 3.5)
    assert d["e"]["kwh"] == pytest.approx(24 + 11 * 3.5)
    assert d["e"]["full_kwh"] == pytest.approx(37 * 0.5)
    assert d["g"]["expected"] == pytest.approx(d["g"]["kwh"], abs=0.1)
    assert d["rooms"] == {"Hall": 18.0} and d["co2"]["g_per_kwh"] == 200
    tabs = {f["tab"] for f in out["findings"]}
    assert {"bill", "savings", "gas", "car", "electricity", "carbon"} <= tabs
    for f in out["findings"]:
        assert f["title"] and f["text"].endswith(".") and "None" not in f["text"] + f["title"]


def test_findings_need_no_data():
    assert views.findings({}, {}) == []


def test_battery_fills_cheap_and_covers_full_price_use():
    days = meter_days(elec_rows(30, car=0))
    out = {b["kwh"]: b for b in views.battery_savings(days, Rates(Tariff(), UTC))}
    # 5 kWh a day moved from 35.85p to 6.6p, with a tenth lost on the way in.
    assert out[5.0]["used_per_day_kwh"] == 5.0
    assert out[5.0]["gbp_per_year"] == pytest.approx(365 * 5 * (0.3585 - 0.066 / 0.9), abs=2)
    # The house only uses 18.5 kWh at the full rate, so more battery than that adds nothing.
    assert out[20.0]["used_per_day_kwh"] == pytest.approx(18.5, abs=0.1)


def test_unusual_day_says_when_it_happened():
    rows = elec_rows(60, car=0)
    odd = START + timedelta(days=50)
    rows = [
        HalfHour(r.at, r.kwh + 2, (r.kwh + 2) * 35.85) if r.at.date() == odd and 16 <= r.at.hour < 20 else r
        for r in rows
    ]
    out = views.unusual_days(meter_days(rows), [], {}, UTC)
    assert [(x["d"], x["fuel"], x["why"]) for x in out] == [(odd.isoformat(), "electricity", "Mostly 16:00 to 20:00.")]


def test_a_temperature_never_reads_minus_zero():
    assert views._deg(-0.3) == "0" and views._deg(-0.6) == "-1" and views._deg(6.4) == "6"


def test_the_car_over_30_days_adds_up_the_settled_days():
    rows = [HalfHour(r.at, r.kwh, r.pence, ev_kwh=1.0, ev_pence=7.0) for r in elec_rows(40, car=0)]
    x = views.car_days(meter_days(rows))
    assert x["days"] == 30 and x["kwh"] == pytest.approx(30 * 48) and x["gbp"] == pytest.approx(30 * 48 * 0.07)


def test_year_on_year_lines_up_weekdays():
    def day(d, kwh):
        return MeterDay(d, [HalfHour(datetime.combine(d, time(), UTC), kwh)], True)

    last = [day(date(2025, 11, 1) + timedelta(days=i), 10.0) for i in range(40)]
    this = [day(d.day + timedelta(weeks=52), 8.0) for d in last]
    assert views.year_on_year(last + this)["change"] == -20
    assert views.year_on_year(this) is None


def test_clock_changes_keep_48_half_hours():
    def day(d):
        a = datetime.combine(d, time(), LONDON).astimezone(UTC)
        b = datetime.combine(d + timedelta(days=1), time(), LONDON).astimezone(UTC)
        return MeterDay(d, [HalfHour(a + i * HALF, 1.0) for i in range(int((b - a) / HALF))], True)

    spring = views._half_hours(day(date(2026, 3, 29)), LONDON, lambda r: r.kwh)
    assert len(spring) == 48 and spring[2] is None and spring[4] == 1.0
    autumn = views._half_hours(day(date(2026, 10, 25)), LONDON, lambda r: r.kwh)
    assert autumn == [1.0] * 48


# Day files


def allocs(start, minutes, parts):
    return [Allocation(start + timedelta(seconds=10 * i), sum(parts.values()), parts) for i in range(minutes * 6)]


def test_timeline_averages_five_minutes_and_resumes(tmp_path):
    t = datetime(2026, 12, 1, 8, tzinfo=UTC)
    rates = Rates(Tariff(), UTC)
    tl = Timeline(tmp_path, UTC)
    tl.add(allocs(t, 2, {"always_on": 300}), rates, [])
    tl = Timeline(tmp_path, UTC)  # restarted part-way through a step
    tl.add(allocs(t + timedelta(minutes=2), 3, {"always_on": 300, "kettle": 2500}), rates, [Day("2026-12-01")])
    rec = json.loads(tl.read("2026-12-01"))
    i = 8 * 12
    assert rec["n"][i] == 30 and sum(rec["n"]) == 30 and len(rec["n"]) == BINS
    assert rec["w"]["always_on"][i] == pytest.approx(300)
    assert rec["w"]["kettle"][i] == pytest.approx(1500, abs=1)
    assert rec["price"][16] == 35.85
    assert tl.days() == ["2026-12-01"]


@pytest.mark.parametrize("name", ["../state", "..%2fstate", "2026-13-01", "", "/etc/passwd", "2026-12-01/../../state"])
def test_timeline_only_reads_days(tmp_path, name):
    (tmp_path / "state.json").write_text("secret")
    assert Timeline(tmp_path / "days", UTC).read(name) is None


# Server


@pytest.fixture
def site(tmp_path):
    tl = Timeline(tmp_path, UTC)
    tl.add(allocs(datetime(2026, 12, 1, 8, tzinfo=UTC), 5, {"always_on": 300}), Rates(Tariff(), UTC), [])
    d = Dashboard("127.0.0.1", 0, tl)
    d.start()
    with httpx.Client(base_url=f"http://127.0.0.1:{d.port}") as c:
        yield d, c
    d.close()


def test_pages_and_data_are_served(site):
    d, c = site
    for path in ("/", "/app.js", "/charts.js", "/style.css"):
        r = c.get(path)
        assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
    assert c.get("/api/live.json").status_code == 404  # nothing yet
    d.put("live", {"a": 1})
    r = c.get("/api/live.json")
    assert r.json() == {"a": 1} and r.headers["content-encoding"] == "gzip"
    assert c.get("/api/live.json", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    d.put("live", {"a": 2})
    assert c.get("/api/live.json", headers={"If-None-Match": r.headers["etag"]}).json() == {"a": 2}
    assert c.get("/api/day/2026-12-01.json").json()["day"] == "2026-12-01"
    assert c.head("/").content == b""


def test_nothing_else_is_served(site):
    _, c = site
    for path in ("/api/day/../../state.json", "/state.json", "/web.py", "/api/day/%2e%2e%2fstate.json"):
        assert c.get(path).status_code == 404
    assert c.post("/").status_code == 404
    assert c.put("/").status_code == 501


def test_page_has_no_inline_code_or_outside_links():
    # The content security policy would block them.
    web = files("wattson") / "web"
    page = (web / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*src=)|<style|\sstyle=|\son\w+=", page)
    for name in ("index.html", "app.js", "charts.js", "style.css"):
        urls = set(re.findall(r"https?://[^\s'\"`)]+", (web / name).read_text(encoding="utf-8")))
        assert urls <= {"http://www.w3.org/2000/svg"}
    assert gzip.compress(page.encode())


def test_ui_kit_is_served_and_about_shows_the_version(site):
    _, c = site
    for path in ("/nt/nt.css", "/nt/nt.js", "/nt/nt-icon.svg"):
        assert c.get(path).status_code == 200
    assert c.get("/nt/nt-kit.json").status_code == 404
    page = c.get("/").text
    assert f'<meta name="nt-app-version" content="{__version__}" />' in page
    assert '<meta name="nt-app-help" content="#tab-guide" />' in page and '<template id="nt-about-more">' in page
    # The kit's page layout: tabs down the left on desktop (13 of them), behind ☰ on phones.
    assert '<body class="nt-shell-page">' in page and '<header class="nt-top">' in page and 'class="nt-nav"' in page


def test_ui_kit_has_no_inline_code_or_outside_links():
    # The kit is copied in by its sync tool; this catches a version that would break under the security policy.
    nt = files("wattson") / "web" / "nt"
    assert 'style="' not in (nt / "nt.js").read_text(encoding="utf-8")
    for name in ("nt.css", "nt.js"):
        urls = set(re.findall(r"https?://[^\s'\"`)]+", (nt / name).read_text(encoding="utf-8")))
        assert urls <= {"http://www.w3.org/2000/svg"}


def test_dashboard_is_off_by_default():
    assert DashboardConfig().port is None


# Replay


def test_replay_adds_whole_days_once(tmp_path):
    folder = tmp_path / "saved"
    folder.mkdir()
    t0 = datetime(2026, 11, 20, tzinfo=UTC)
    # Two whole days and a bit of a third.
    readings = [[(t0 + timedelta(seconds=10 * i)).isoformat(), 400.0] for i in range(2 * 8640 + 600)]
    (folder / "a.json").write_text(json.dumps(readings))
    s = Settings("k", "A", "http://ha", "t", "m", state_dir=tmp_path)
    samples = load_samples(folder)
    assert samples[0] == Sample(t0, 400.0)
    rates = Rates(Tariff(), UTC)
    amb = Ambient(UTC)
    assert replay(s, samples, rates, amb) == ["2026-11-20", "2026-11-21"]
    assert replay(s, samples, rates, amb) == []
    days = Ledger(tmp_path / "state.json", UTC).completed_days()
    assert [d.day for d in days] == ["2026-11-20", "2026-11-21"]
    assert sum(days[0].kwh.values()) == pytest.approx(9.6)
    assert Timeline(tmp_path / "days", UTC).days() == ["2026-11-20", "2026-11-21"]


# Weather broadcasts anyone on the network could send


def test_malformed_broadcasts_are_ignored():
    now = datetime.now(UTC)
    listener = TempestListener("127.0.0.1", 0)
    try:
        good = [int(now.timestamp()), 0, 0, 0, 0, 0, 0, 4.5, 0, 120]
        bad = [
            ["x"] * 10,
            [float("1e400"), *good[1:]],
            [None, *good[1:]],
            [10**12, *good[1:]],
            "text",
            5,
        ]
        for obs in (bad, 7, {"a": 1}, None):
            listener.receive(json.dumps({"type": "obs_st", "serial_number": "ST-1", "obs": obs}).encode())
        assert listener.readings(now - HOUR, now + HOUR) == []
        odd = [*good[:7], "hot", 0, -5]
        listener.receive(json.dumps({"type": "obs_st", "serial_number": "ST-2", "obs": [odd]}).encode())
        listener.receive(json.dumps({"type": "obs_st", "serial_number": "ST-1", "obs": [good]}).encode())
        (r,) = listener.readings(now - HOUR, now + HOUR)
        assert (r.temp_c, r.lux) == (4.5, 120)
    finally:
        listener._sock.close()


def test_first_poll_fills_the_day_from_memory(tmp_path):
    from tests.test_cycle import NOW, FakeHA, FakeOctopus, FakePub
    from wattson import main

    s = Settings("k", "A-1", "http://ha", "t", "mqtt", state_dir=tmp_path)
    ledger = Ledger(tmp_path / "state.json", UTC)
    ledger.state.last_ts = (NOW - timedelta(minutes=20)).isoformat()  # upgraded from a version without the dashboard
    ledger.state.today = Day(NOW.date().isoformat())
    tl, site = Timeline(tmp_path / "days", UTC), mock.Mock()
    with mock.patch.object(main, "datetime", mock.Mock(now=lambda tz=None: NOW)):
        main.cycle(
            s,
            FakeOctopus(),
            FakeHA(),
            ledger,
            FakePub(),
            Rates(s.tariff, UTC),
            main.Buffer(),
            None,
            None,
            None,
            tl,
            site,
        )
    rec = json.loads(tl.read(NOW.date().isoformat()))
    assert sum(1 for n in rec["n"] if n) > 130  # eleven hours and more, not just the last few minutes
    names = [c.args[0] for c in site.put.call_args_list]
    assert names == ["status", "live", "days"]
    json.dumps(site.put.call_args_list[1].args[1])


def test_unexplained_use_is_averaged_by_hour_weekdays_and_weekends_apart(tmp_path):
    from wattson.timeline import BINS, Timeline
    from wattson.views import unexplained_by_hour

    folder = tmp_path / "days"
    folder.mkdir()
    for day, evening in (("2026-12-01", 900.0), ("2026-12-02", 1100.0), ("2026-12-05", 1500.0)):  # Tue, Wed, Sat
        bg = [200.0] * BINS
        for i in range(18 * 12, 19 * 12):
            bg[i] = evening
        rec = {
            "day": day,
            "n": [3] * BINS,
            "w": {"background": bg, "unidentified": [50.0] * BINS},
            "price": [None] * 48,
        }
        (folder / f"{day}.json").write_text(json.dumps(rec))
    part = {"day": "2026-12-03", "n": [3] * 100 + [0] * (BINS - 100), "w": {"background": [9999.0] * BINS}, "price": []}
    (folder / "2026-12-03.json").write_text(json.dumps(part))  # a part day is left out
    u = unexplained_by_hour(Timeline(folder, UTC))
    assert u["days"] == {"weekdays": 2, "weekends": 1}
    assert u["weekdays"]["background"][18] == 1000 and u["weekdays"]["background"][3] == 200
    assert u["weekends"]["background"][18] == 1500
    assert u["weekdays"]["unidentified"][0] == 50


def test_about_shows_the_build_date_when_the_build_recorded_it(tmp_path, monkeypatch):
    from wattson import version, web

    record = tmp_path / "_build.json"
    record.write_text('{"commit": null, "built": "2026-12-22T10:15:00+00:00"}', encoding="utf-8")
    monkeypatch.setattr(version, "RECORD", record)
    monkeypatch.setattr(version.about, "__defaults__", (record,))
    assert b'<meta name="nt-app-date" content="2026-12-22" />' in web.page("index.html")
    record.unlink()
    assert b'<meta name="nt-app-date" content="" />' in web.page("index.html")


def test_the_page_can_be_installed_as_an_app(tmp_path):
    site = Dashboard("127.0.0.1", 0, Timeline(tmp_path, UTC))
    site.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{site.port}") as c:
            home = c.get("/")
            assert "manifest-src 'self'" in home.headers["content-security-policy"]
            assert 'rel="manifest" href="app.webmanifest"' in home.text
            r = c.get("/app.webmanifest")
            assert r.headers["content-type"] == "application/manifest+json"
            app = r.json()
            assert app["display"] == "standalone" and app["start_url"] == "/"
            for icon in [*app["icons"], {"src": "/icon-apple-180.png", "sizes": "180x180"}]:
                png = c.get(icon["src"])
                assert png.headers["content-type"] == "image/png" and png.content[:4] == b"\x89PNG"
                size = int.from_bytes(png.content[16:20])
                assert f"{size}x{size}" == icon["sizes"]
            tabs = set(re.findall(r"^  (\w+): \{ name:", c.get("/app.js").text, re.M))
            assert {s["url"].removeprefix("/#") for s in app["shortcuts"]} <= tabs
    finally:
        site.close()
