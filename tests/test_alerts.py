import json
import tarfile
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from wattson import alerts, backup, main, outlook, smartcharge
from wattson.alerts import Alerts
from wattson.allocate import StepSeries
from wattson.config import AlertConfig, Settings, Tariff
from wattson.homeassistant import HomeAssistant
from wattson.ledger import Ledger
from wattson.meter import MeterDay
from wattson.octopus import HalfHour
from wattson.tariff import Rates
from wattson.tariffwatch import TariffWatch, billed_prices, describe, read_states

LONDON = ZoneInfo("Europe/London")
HALF = timedelta(minutes=30)
NOON = datetime(2026, 12, 3, 12, tzinfo=UTC)


# Following the tariff


def rates_for(day, full=0.3585, cheap=0.066, extra=(), tz=UTC):
    a = datetime.combine(day, time(), tz)
    out = []
    for i in range(48):
        t = a + i * HALF
        low = t.hour < 5 or (t.hour == 5 and t.minute == 0) or (t.hour == 23 and t.minute == 30) or t.hour in extra
        out.append({"start": t.isoformat(), "end": (t + HALF).isoformat(), "value_inc_vat": cheap if low else full})
    return out


def ha_states(today, tomorrow=None, standing="0.4485"):
    e = "event.octopus_energy_electricity_1_2_"
    s = [
        {"entity_id": e + "current_day_rates", "state": "x", "attributes": {"rates": today}},
        {
            "entity_id": e + "export_current_day_rates",
            "state": "x",
            "attributes": {"rates": rates_for(NOON.date(), 0.15)},
        },
        {"entity_id": "event.octopus_energy_gas_1_2_current_day_rates", "state": "x", "attributes": {"rates": []}},
        {
            "entity_id": "sensor.octopus_energy_electricity_1_2_current_standing_charge",
            "state": standing,
            "attributes": {},
        },
    ]
    if tomorrow:
        s.append({"entity_id": e + "next_day_rates", "state": "x", "attributes": {"rates": tomorrow}})
    return s


def watch(tmp_path, tariff=None):
    tariff = tariff or Tariff()
    rates = Rates(tariff, UTC)
    return TariffWatch(tmp_path / "tariff.json", tariff, rates, UTC), tariff, rates


def test_new_prices_are_followed_and_remembered(tmp_path):
    w, tariff, rates = watch(tmp_path)
    w.follow(ha_states(rates_for(NOON.date(), 0.41, 0.08), standing="0.5"), NOON)
    assert (tariff.peak_p, tariff.offpeak_p, tariff.standing_p_per_day) == (41.0, 8.0, 50.0)
    assert (tariff.offpeak_start, tariff.offpeak_end) == ("23:30", "05:30")
    assert rates.pence(NOON) == 41.0 and w.following
    again = Tariff()
    TariffWatch(tmp_path / "tariff.json", again, Rates(again, UTC), UTC)
    assert again == tariff


def test_tomorrows_change_is_known_today_but_not_used_yet(tmp_path):
    w, tariff, rates = watch(tmp_path)
    tomorrow = NOON.date() + timedelta(days=1)
    w.follow(ha_states(rates_for(NOON.date()), rates_for(tomorrow, 0.41)), NOON)
    assert tariff.peak_p == 35.85 and w.change is None
    assert w.coming["from"] == "2026-12-04" and w.coming["new"]["full_p"] == 41.0
    assert rates.pence(NOON + timedelta(days=1)) == 41.0
    w.follow(ha_states(rates_for(tomorrow, 0.41)), NOON + timedelta(days=1))
    assert tariff.peak_p == 41.0 and w.coming is None and w.change["from"] == "2026-12-04"


def test_a_smart_charge_does_not_move_the_usual_hours(tmp_path):
    w, tariff, _ = watch(tmp_path)
    tomorrow = NOON.date() + timedelta(days=1)
    w.follow(ha_states(rates_for(NOON.date(), extra=(21, 22, 23)), rates_for(tomorrow)), NOON)
    assert (tariff.offpeak_start, tariff.offpeak_end) == ("23:30", "05:30")


def test_flat_and_ever_changing_tariffs(tmp_path):
    day = NOON.date()
    flat, _ = read_states(ha_states(rates_for(day, 0.25, 0.25)))
    p = describe(flat, day, UTC)
    assert (p.full_p, p.cheap_p) == (25.0, 25.0)
    agile = rates_for(day)
    for i, r in enumerate(agile):
        r["value_inc_vat"] = 0.1 + 0.005 * i
    w, tariff, rates = watch(tmp_path)
    w.follow(ha_states(agile), NOON)
    assert tariff == Tariff()  # there is no full and cheap rate to put there
    assert rates.pence(NOON) == pytest.approx(22.0)  # but each half hour is still right


def test_local_times_are_used_in_summer():
    day = date(2026, 7, 1)
    slots, _ = read_states(ha_states(rates_for(day, tz=LONDON)))
    p = describe(slots, day, LONDON)
    assert (p.cheap_from, p.cheap_to) == ("23:30", "05:30")


def test_nothing_from_home_assistant_changes_nothing(tmp_path):
    w, tariff, _ = watch(tmp_path)
    w.follow([], NOON)
    w.follow(ha_states([]), NOON)
    assert tariff == Tariff() and w.source == "config"


def billed_day(d, full=35.85, cheap=6.6, kwh=0.5, car=0.0):
    t0 = datetime.combine(d, time(), UTC)
    rows = []
    for i in range(48):
        p = cheap if i < 11 else full
        rows.append(HalfHour(t0 + i * HALF, kwh + car, (kwh + car) * p, 44.85 / 48, car, car * p))
    return MeterDay(d, rows, True)


def test_price_changes_are_found_in_the_bills(tmp_path):
    days = [billed_day(date(2026, 10, 1) + timedelta(days=i), 28.4 if i < 15 else 35.85) for i in range(30)]
    days[5] = billed_day(days[5].day, 33.0)  # one odd day isn't a new price
    assert [(x["from"], x["full_p"]) for x in billed_prices(days)] == [("2026-10-01", 28.4), ("2026-10-16", 35.85)]
    w, tariff, _ = watch(tmp_path, Tariff(peak_p=28.4))
    w.learn(days)
    assert tariff.peak_p == 35.85 and w.source == "billed"


# Sending


@pytest.fixture
def phone(tmp_path):
    sent = []
    a = Alerts(AlertConfig("notify.phone"), lambda *m: sent.append(m), tmp_path / "alerts.json", UTC)
    a.sent = sent
    return a


def test_each_message_goes_once_even_after_a_restart(phone, tmp_path):
    assert phone.offer("weekly", "1", "T", "M", NOON)
    assert not phone.offer("weekly", "1", "T", "M", NOON)
    again = Alerts(phone.cfg, lambda *m: phone.sent.append(m), tmp_path / "alerts.json", UTC)
    assert not again.offer("weekly", "1", "T", "M", NOON)
    assert again.offer("weekly", "2", "T", "M", NOON)
    assert phone.sent[0] == ("T", "M", "wattson_weekly")


def test_night_waits_and_failures_are_tried_again(phone):
    night = NOON.replace(hour=23)
    assert not phone.offer("cold", "1", "T", "M", night)
    assert phone.offer("cold", "1", "T", "M", night + timedelta(hours=9))
    phone._send = mock.Mock(side_effect=httpx.ConnectError("down"))
    assert not phone.offer("price", "1", "T", "M", NOON)
    phone._send = mock.Mock()
    assert phone.offer("price", "1", "T", "M", NOON)


def test_kinds_can_be_turned_off_and_nothing_goes_without_a_phone(tmp_path):
    send = mock.Mock()
    assert not Alerts(AlertConfig("x", off=["cold"]), send, tmp_path / "a.json", UTC).offer("cold", "1", "T", "M", NOON)
    assert not Alerts(AlertConfig(), send, tmp_path / "a.json", UTC).offer("cold", "1", "T", "M", NOON)
    send.assert_not_called()
    with pytest.raises(SystemExit):
        AlertConfig(quiet=["late", "early"])
    with pytest.raises(SystemExit):
        AlertConfig(quiet=[1320, 450])  # what YAML makes of 22:00 without quotes


def test_home_assistant_gets_the_message():
    calls = []

    def reply(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=[])

    ha = HomeAssistant("http://ha", "t", httpx.Client(transport=httpx.MockTransport(reply)))
    ha.notify(AlertConfig("notify.mobile_app_x").notify, "T", "M", "tag", "http://w/")
    path, body = calls[0]
    assert path == "/api/services/notify/mobile_app_x"
    assert body["title"] == "T" and body["data"] == {"tag": "tag", "url": "http://w/", "clickAction": "http://w/"}


# What is said


def price_at(now, *spans):
    rates = Rates(Tariff(), UTC)
    rates.set_dispatches([(now.replace(hour=a, minute=0), now.replace(hour=b, minute=0)) for a, b in spans])
    return outlook.price_now(rates, [], now)


def test_cheap_electricity_is_announced_once_per_spell(phone):
    t = NOON.replace(hour=14, minute=5)
    tariff = Tariff()
    assert not alerts.cheap_now(phone, price_at(t), tariff, t)
    assert alerts.cheap_now(phone, price_at(t, (14, 17)), tariff, t)
    assert "6.6p until 17:00" in phone.sent[0][1]
    later = t + timedelta(hours=1)
    assert not alerts.cheap_now(phone, price_at(later, (14, 17)), tariff, later)
    over, again = NOON.replace(hour=18), NOON.replace(hour=20)
    assert not alerts.cheap_now(phone, price_at(over, (14, 17)), tariff, over)
    assert alerts.cheap_now(phone, price_at(again, (20, 22)), tariff, again)


def test_cheap_electricity_too_short_or_at_night_is_not_news(phone):
    tariff = Tariff()
    phone.cfg.quiet = ["00:00", "00:01"]
    for t, spans in (
        (NOON.replace(hour=15, minute=45), [(14, 16)]),  # fifteen minutes left
        (NOON.replace(hour=23, minute=45), []),  # the usual hours
        (NOON.replace(hour=22, minute=40), [(22, 23)]),  # about to be cheap anyway
    ):
        assert not alerts.cheap_now(phone, price_at(t, *spans), tariff, t)
    assert phone.sent == []


def test_rising_base_load_is_announced_with_its_cost(phone):
    ins = {"base_load_change": (90, {"cost_per_year_gbp": 170}), "base_load_rising": ("ON", {})}
    assert alerts.base_load(phone, ins, NOON) and not alerts.base_load(phone, ins, NOON + timedelta(days=30))
    assert "90 W more" in phone.sent[0][1] and "£170" in phone.sent[0][1]
    assert not alerts.base_load(phone, {}, NOON)


def costs_for(start, n, total=15.0):
    one = {"electricity": 9.0, "car": 2.0, "gas": total - 9.0, "total": total}
    return {start + timedelta(days=i): one for i in range(n)}


def test_weekly_summary_waits_for_the_whole_week(phone):
    today = NOON.date()  # a Thursday
    monday = date(2026, 11, 23)
    costs = costs_for(monday - timedelta(days=7), 13)
    temps = {d: [4.0] * 24 for d in costs}
    assert not alerts.weekly(phone, costs, temps, NOON)
    costs[date(2026, 11, 29)] = {"electricity": 20.0, "car": 10.0, "gas": 8.0, "total": 28.0}
    assert alerts.weekly(phone, costs, temps, NOON)
    title, text, _ = phone.sent[0]
    assert title == "Your energy last week: £118"
    assert "£13.00 more than the week before" in text and "Sunday cost the most, at £28" in text
    assert "°C" not in text  # one day's temperature is missing
    assert not alerts.weekly(phone, costs, temps, NOON + timedelta(days=1)) and today.weekday() == 3


def test_cold_spell_needs_two_cold_dear_days(phone):
    d0 = NOON.date()
    costs = costs_for(d0 - timedelta(days=20), 18)
    temps = {d: [8.0] * 24 for d in costs}

    def ahead(*days):
        return [
            {"d": (d0 + timedelta(days=i + 1)).isoformat(), "gbp": g, "temp": t, "forecast": True}
            for i, (g, t) in enumerate(days)
        ]

    assert not alerts.cold_spell(phone, ahead((14, 8), (22, 2), (14, 8), (14, 8)), costs, temps, NOON)
    assert not alerts.cold_spell(phone, ahead((22, 8), (22, 8)), costs, temps, NOON)  # dear, but not cold
    assert alerts.cold_spell(phone, ahead((14, 8), (22, 2), (24, 0), (14, 8)), costs, temps, NOON)
    assert "Sat 5 Dec to Sun 6 Dec" in phone.sent[0][1] and "£16.00 more" in phone.sent[0][1]
    # The forecast shifting by a day isn't a second spell.
    later = NOON + timedelta(hours=6)
    assert not alerts.cold_spell(phone, ahead((22, 2), (24, 0)), costs, temps, later)


def test_a_price_change_is_announced_once_though_seen_twice(phone, tmp_path):
    w, _, _ = watch(tmp_path)
    tomorrow = NOON.date() + timedelta(days=1)
    w.follow(ha_states(rates_for(NOON.date()), rates_for(tomorrow, 0.41)), NOON)
    assert alerts.price_change(phone, w.coming, w.change, NOON)
    assert phone.sent[0][0] == "Electricity prices change tomorrow" and "35.85p to 41p" in phone.sent[0][1]
    next_day = NOON + timedelta(days=1)
    w.follow(ha_states(rates_for(tomorrow, 0.41)), next_day)
    assert not alerts.price_change(phone, w.coming, w.change, next_day)


def test_day_costs_need_both_fuels():
    d = date(2026, 12, 1)
    e, g = billed_day(d, car=0.1), MeterDay(d, [HalfHour(datetime.combine(d, time(), UTC), 50.0, 393.0, 28.9)], True)
    out = alerts.day_costs([e, billed_day(d + timedelta(days=1))], [g])
    assert list(out) == [d]
    assert out[d]["total"] == pytest.approx(out[d]["electricity"] + out[d]["gas"])
    assert out[d]["gas"] == pytest.approx(4.219)


# Backups


def data(tmp_path):
    (tmp_path / "days").mkdir()
    (tmp_path / "state.json").write_text('{"a": 1}')
    (tmp_path / "days" / "2026-12-01.json").write_text('{"day": "2026-12-01"}')
    (tmp_path / "backfill").mkdir()
    (tmp_path / "backfill" / "x.json").write_text("[]")
    return tmp_path


def test_backup_restores_what_was_there(tmp_path):
    d = data(tmp_path)
    path = backup.make(d, NOON, UTC)
    assert path.name == "wattson-2026-12-03.tar.gz"
    assert backup.make(d, NOON, UTC) is None  # one a day
    with tarfile.open(path) as tar:
        assert sorted(tar.getnames()) == ["days/2026-12-01.json", "state.json"]
        tar.extractall(tmp_path / "restored", filter="data")
    assert json.loads((tmp_path / "restored" / "state.json").read_text()) == {"a": 1}
    # The next waits for the small hours.
    assert backup.make(d, NOON + timedelta(hours=13), UTC) is None
    assert backup.make(d, NOON + timedelta(hours=16), UTC).name == "wattson-2026-12-04.tar.gz"


def test_a_damaged_file_is_noticed_and_not_kept(tmp_path):
    d = data(tmp_path)
    (d / "state.json").write_text('{"a": ')
    with pytest.raises(backup.BackupError):
        backup.make(d, NOON, UTC)
    assert backup.status(d) is None


def test_old_backups_are_thinned_out(tmp_path):
    for i in range(500):
        (tmp_path / f"wattson-{date(2025, 8, 1) + timedelta(days=i)}.tar.gz").write_text("")
    (tmp_path / "keep-me.txt").write_text("")
    backup.prune(tmp_path)
    names = sorted(p.name[8:18] for p in tmp_path.glob("wattson-*"))
    assert names[-14:] == [(date(2025, 8, 1) + timedelta(days=i)).isoformat() for i in range(486, 500)]
    assert sum(n.endswith("-01") for n in names) == 12 and len(names) <= 26
    assert (tmp_path / "keep-me.txt").exists()


def test_stalled_copies_and_failed_backups_are_announced(phone, tmp_path):
    d = data(tmp_path)
    state = main.keep_backup(d, UTC, phone, NOON)
    assert state["latest"] == "2026-12-03" and state["copied_at"] is None and phone.sent == []
    copied = d / "backups" / "copied.json"
    copied.write_text(json.dumps({"at": NOON.isoformat(), "to": "the NAS"}))
    main.keep_backup(d, UTC, phone, NOON + timedelta(days=1))
    assert phone.sent == []
    main.keep_backup(d, UTC, phone, NOON + timedelta(days=4))
    assert "haven't reached the NAS since 2026-12-03" in phone.sent[0][1]
    copied.write_text("{")  # damaged: carry on as if there were no copies
    assert backup.status(d)["copied_at"] is None
    with mock.patch.object(backup, "make", side_effect=OSError("full")):
        main.keep_backup(d, UTC, phone, NOON + timedelta(days=8))
    assert "disk full" in phone.sent[-1][1]


def test_hourly_step_sends_and_backs_up(tmp_path, phone):
    """The wiring: prices, alerts and the backup all take part."""
    folder = tmp_path / "data"
    folder.mkdir()
    house = SimpleNamespace(
        refresh=mock.Mock(),
        s=SimpleNamespace(state_dir=data(folder)),
        rates=SimpleNamespace(tz=UTC),
        meter=SimpleNamespace(complete_days=lambda f: [], filling=True),
        insights=lambda days, now: {"base_load_change": (90, {}), "base_load_rising": ("ON", {})},
        temps=lambda now: {},
    )
    ledger = SimpleNamespace(completed_days=list, state=SimpleNamespace(today=None))
    pub, w = mock.Mock(), mock.Mock(coming=None, change=None)
    with mock.patch.object(outlook, "build", return_value=({}, {})):
        main.house_cycle(house, None, ledger, pub, NOON, None, w, phone)
    w.learn.assert_called_once()
    published = pub.publish_insights.call_args.args[0]
    assert published["last_backup"][0] == "2026-12-03"
    assert [m[2] for m in phone.sent] == ["wattson_base_load"]


# Smart charges as they happen


def at(h, m=0, day=3):
    return datetime(2026, 12, day, h, m, tzinfo=UTC)


def test_only_charging_with_octopus_in_control_is_cheap():
    power = StepSeries([(at(12), 0), (at(13, 5), 7400), (at(14, 10), 0), (at(16), 7400), (at(17), 0)])
    modes = [
        (at(12), "smart_charge"),
        (at(13, 20), "unavailable"),
        (at(13, 22), "smart_charge"),
        (at(15), "max_charge"),
    ]
    assert smartcharge.used(power, modes, at(12), at(18)) == {at(13), at(13, 30), at(14)}
    assert smartcharge.used(None, modes, at(12), at(18)) == set()
    assert smartcharge.used(power, [], at(12), at(18)) == set()


@pytest.mark.parametrize(
    ("now", "text", "expected"),
    [
        (at(19, 30), "19:00-00:00, 02:00-02:30, 05:30-06:00",
         [(at(19), at(0, day=4)), (at(2, day=4), at(2, 30, day=4))]),
        (at(16), "22:00-05:13", [(at(22), at(5, 13, day=4))]),
        (at(1), "22:00-05:13, 05:30-06:00", [(at(22, day=2), at(5, 13))]),
        (at(12), "10:55-11:40, 11:41-11:56, 00:00-04:00", [(at(0, day=4), at(4, day=4))]),
        (at(16), "02:00-03:00", [(at(2, day=4), at(3, day=4))]),
        (at(12), "unknown", []),
    ],
)  # fmt: skip
def test_the_chargers_schedule_becomes_real_times(now, text, expected):
    assert smartcharge.schedule(text, now, UTC) == expected


def charger_ha(mode="smart_charge", tariff=True):
    states = [
        {"entity_id": "select.ohme_home_pro_charge_mode", "state": mode},
        {"entity_id": "sensor.ohme_home_pro_charge_slots", "state": "19:00-00:00, 02:00-02:30, 05:30-06:00"},
    ]
    if tariff:
        states.append({"entity_id": "binary_sensor.octopus_energy_x_intelligent_dispatching", "state": "off"})
    return SimpleNamespace(states=lambda: states, raw_history=lambda ids, a, b: {ids[0]: [(a, mode)]})


def smart(tmp_path, ha, now=None, planned=None, power_on=True):
    s = Settings("k", "A", "http://ha", "t", "m")
    ledger = Ledger(tmp_path / "state.json", UTC)
    now = now or at(19, 26)
    power = StepSeries([(at(12), 0), (at(19), 7500 if power_on else 0)])
    planned = [] if planned is None else planned
    return main.smart_charging(s, ha, ledger, power, planned, at(12), now, UTC), planned, ledger


def test_a_smart_charge_is_cheap_at_once_and_after_a_restart(tmp_path):
    cheap, planned, ledger = smart(tmp_path, charger_ha())
    assert cheap == [(at(19), at(19, 30))] and planned[0] == (at(19, 26), at(0, day=4))
    rates = Rates(Tariff(), UTC)
    rates.set_dispatches(cheap)
    price = outlook.price_now(rates, planned, at(19, 26))
    assert price["price_now"][0] == 6.6 and price["cheap_now"][1]["until"].startswith("2026-12-04T05:30")
    ledger.save()
    again = Ledger(tmp_path / "state.json", UTC)
    assert again.state.smart_slots == [at(19).isoformat()]
    assert smartcharge.remember(again.state.smart_slots, {at(12, day=7)}, at(13, day=7)) == [at(12, day=7).isoformat()]


def test_other_charging_stays_at_the_full_rate(tmp_path):
    assert smart(tmp_path, charger_ha("max_charge"))[:2] == ([], [])
    assert smart(tmp_path, charger_ha(tariff=False))[:2] == ([], [])  # another tariff
    cheap, planned, _ = smart(tmp_path, charger_ha(), power_on=False)
    assert cheap == [] and planned == [(at(2, day=4), at(2, 30, day=4))]  # the slot that should be on isn't
    broken = SimpleNamespace(states=mock.Mock(side_effect=httpx.ConnectError("down")))
    assert smart(tmp_path, broken)[0] == []
