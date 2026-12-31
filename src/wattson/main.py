"""Polling loop: fetch new readings, allocate them, update the day's totals, publish."""

from __future__ import annotations

import logging
import signal
import time
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from zoneinfo import ZoneInfo

from . import alerts, analytics, backup, config, heartbeat, outlook, smartcharge, switches, version, views
from .allocate import StepSeries, SumSeries, run
from .ambient import Ambient
from .appliances import starts as run_starts
from .devices import DeviceStore
from .hastats import HAStats
from .homeassistant import HomeAssistant
from .house import HouseInsights
from .ledger import Ledger
from .meter import MeterStore
from .meterfeed import MeterFeed
from .models import Sample
from .octopus import CHUNK, Octopus
from .publish import Publisher
from .tariff import Rates, fetch_rates, half_hour
from .tariffwatch import TariffWatch
from .tempest import Reading, Tempest, TempestListener, Weather
from .timeline import Timeline
from .web import Dashboard

log = logging.getLogger("wattson")

BUFFER = timedelta(hours=12)  # readings kept in memory so long loads are seen whole
RELIST_MARGIN = timedelta(hours=2)  # events this close to the start of the buffer may be cut short
OVERLAP = timedelta(minutes=15)  # re-fetch this much in case late readings arrive
# A router notices a computer some time after it starts, and lets it go minutes after it stops, so its steps are
# read further out than a light's.
TRACKER_SIDE = (timedelta(minutes=4), timedelta(minutes=10))


class Buffer:
    def __init__(self) -> None:
        self.samples: dict[datetime, float] = {}

    def extend(self, new: list[Sample], now: datetime) -> list[Sample]:
        for x in new:
            self.samples[x.at] = x.watts
        cutoff = now - BUFFER
        self.samples = {t: w for t, w in self.samples.items() if t >= cutoff}
        return [Sample(t, w) for t, w in sorted(self.samples.items())]

    @property
    def end(self) -> datetime | None:
        return max(self.samples) if self.samples else None


class WeatherBuffer:
    def __init__(self) -> None:
        self.readings: dict[datetime, Reading] = {}

    def extend(self, new: list[Reading], now: datetime) -> Weather:
        for r in new:
            self.readings[r.at] = r
        cutoff = now - BUFFER - timedelta(hours=1)
        self.readings = {t: r for t, r in self.readings.items() if t >= cutoff}
        return Weather(list(self.readings.values()))

    @property
    def end(self) -> datetime | None:
        return max(self.readings) if self.readings else None


def source(eid: str, fixed: dict, measured: dict, learned: dict) -> str:
    """Where a light's wattage comes from, for the dashboard."""
    if eid in fixed:
        return "set"
    if eid in measured:
        return "plug"
    return "learned" if eid in learned else "assumed"


def plug_steps(
    samples: list[Sample],
    history: dict[str, switches.Changes],
    fed: dict[str, dict],
    each: dict[str, StepSeries],
    since: datetime | None,
    until: datetime,
) -> list[dict]:
    """Switchings of the lights each plug feeds, measured on that plug's own reading at the meter's times."""
    out = []
    for plug in {f["plug"] for f in fed.values()}:
        series = each.get(plug)
        if series is None:
            continue
        readings = [Sample(x.at, series.at(x.at)) for x in samples]
        mine = {eid: ch for eid, ch in history.items() if (fed.get(eid) or {}).get("plug") == plug}
        out += switches.steps(readings, mine, since, until, switches.PLUG_SIDE)
    return sorted(out, key=lambda o: o["t"])


def new_readings(octo: Octopus, start: datetime, now: datetime) -> list[Sample]:
    """Readings since ``start``. The newest are asked for first, and if there are none the rest are left alone:
    asking for hours of nothing on every poll uses up Octopus's hourly limit."""
    recent = max(start, now - CHUNK)
    new = octo.telemetry(recent, now)
    return octo.telemetry(start, recent) + new if new and recent > start else new


def show_freshness(web: Dashboard | None, ledger: Ledger, s) -> None:
    """Tell the dashboard when the meter was last heard from, so it can say when the live figures are old."""
    last = ledger.state.last_reading
    if last is None and ledger.last_ts is not None:  # saved before it was kept: counting stops this far short of it
        last = (ledger.last_ts + timedelta(minutes=s.settle_minutes)).isoformat()
    if web is not None:
        web.put("status", {"last_reading": last, "max_lag_minutes": s.max_lag_minutes})


def update_weather(
    tempest: Tempest | TempestListener, wbuf: WeatherBuffer, amb: Ambient, since: datetime, now: datetime
) -> None:
    fetch_from = (wbuf.end - OVERLAP) if wbuf.end else since
    try:
        new = tempest.readings(fetch_from, now)
    except Exception as e:  # noqa: BLE001 - weather is optional; carry on with what we have
        log.warning("Could not fetch Tempest readings: %s", type(e).__name__)
        new = []
    amb.weather = wbuf.extend(new, now)


def cycle(
    s,
    octo: Octopus,
    ha: HomeAssistant,
    ledger: Ledger,
    pub: Publisher,
    rates: Rates,
    buf: Buffer,
    amb: Ambient | None = None,
    tempest: Tempest | TempestListener | None = None,
    wbuf: WeatherBuffer | None = None,
    timeline: Timeline | None = None,
    web: Dashboard | None = None,
    devices: DeviceStore | None = None,
    phone: alerts.Alerts | None = None,
) -> float | None:
    """Run one poll. Returns the age of the newest meter reading in minutes, or None if there are none."""
    tz = ZoneInfo(s.timezone)
    amb = amb or Ambient(tz, heating_base_c=s.heating_base_c)
    now = datetime.now(UTC)
    fetch_from = (buf.end - OVERLAP) if buf.end else (now - BUFFER)
    samples = buf.extend(new_readings(octo, fetch_from, now), now)
    if samples:
        ledger.state.last_reading = samples[-1].at.isoformat()
    show_freshness(web, ledger, s)
    if not samples:
        log.info("No readings yet")
        return None
    start = samples[0].at
    lag = (now - samples[-1].at).total_seconds() / 60
    settle = samples[-1].at - timedelta(minutes=s.settle_minutes)
    prev = ledger.last_ts
    if tempest is not None and wbuf is not None:
        update_weather(tempest, wbuf, amb, start - timedelta(hours=1), now)

    planned: list[tuple[datetime, datetime]] = []
    cheap = ha.dispatches(s.house.dispatching, now, planned) if s.house.dispatching else []

    fed: dict[str, dict] = {}
    linked: dict[str, dict] = {}
    if devices is not None:  # categories may have been changed on the dashboard since the last poll
        s.known_loads, s.category_labels = devices.loads(), devices.labels()
        fed, linked = devices.feeds(), devices.signals()
    each: dict[str, StepSeries] = {}
    known = ha.known_series(s.known_loads, start - timedelta(hours=1), now, each)
    if s.house.dispatching:
        cheap += smart_charging(s, ha, ledger, known.get("ev"), planned, start, now, tz)
        rates.set_dispatches(cheap)

    # Lights and other switched loads: learn each one's wattage from new switchings, then take it out.
    # A light or socket fed by a measured plug is already in that plug's reading. It is learned from the plug,
    # which sees nothing else, and not taken out of the meter a second time.
    rules = ha.switched_entities(s.switched_loads)
    for eid, f in fed.items():
        rules.setdefault(eid, config.SwitchedLoad(eid, category=f["category"], exclude=[]))
    # Things that only say they are on, such as a TV or a computer: learned from the meter like a light,
    # and nothing is taken out for one until its wattage is learned.
    for eid, x in linked.items():
        rules.setdefault(eid, config.SwitchedLoad(eid, category=x["category"], assumed_watts=0.0, exclude=[]))
    history = ha.on_off_history(sorted(rules), start - timedelta(hours=1), now)
    ledger.state.plug_steps = switches.remember(
        ledger.state.plug_steps, plug_steps(samples, history, fed, each, prev, settle)
    )
    fixed = {eid: rule.watts for eid, rule in rules.items() if rule.watts is not None}
    by_plug = {e: d for e, d in switches.estimate_detail(ledger.state.plug_steps, fixed).items() if e in fed}
    measured = {e: d["w"] for e, d in by_plug.items()}
    trackers = {eid: ch for eid, ch in history.items() if eid.startswith("device_tracker.")}
    near = {eid: ch for eid, ch in history.items() if eid not in trackers}
    new_steps = switches.steps(samples, near, prev, settle) + switches.steps(
        samples, trackers, prev, settle, TRACKER_SIDE
    )
    ledger.state.light_steps = switches.remember(ledger.state.light_steps, sorted(new_steps, key=lambda o: o["t"]))
    # The meter still steps when a fed light switches, so its wattage is known when fitting the others.
    by_meter = switches.estimate_detail(ledger.state.light_steps, {**measured, **fixed})
    watts = {**{e: d["w"] for e, d in by_meter.items()}, **measured, **fixed}
    watts = {eid: w for eid, w in watts.items() if eid in rules and w}
    # A check on learning from the meter: what it makes of each light a plug measures, if it had no plug.
    blind = switches.estimate_all(ledger.state.light_steps, fixed) if measured else {}
    sure = {**by_meter, **by_plug}
    rooms = devices.rooms() if devices is not None else {}
    ledger.state.lights = {
        eid: {
            "name": (linked.get(eid) or {}).get("name")
            or (fed.get(eid) or {}).get("name")
            or getattr(ha, "names", {}).get(eid, eid),
            "watts": round(watts.get(eid, rule.assumed_watts), 1),
            "source": source(eid, fixed, measured, watts),
            **({"n": sure[eid]["n"], "pm": sure[eid]["pm"]} if eid in sure and eid not in fixed else {}),
            **({"meter_watts": round(blind[eid], 1)} if eid in measured and eid in blind else {}),
            **({"room": rooms[eid]} if eid in rooms else {}),
            **({"plug": fed[eid]["plug_name"], "counted_in": fed[eid]["category"]} if eid in fed else {}),
            **({"signal": True, "counted_in": linked[eid]["category"]} if eid in linked and eid not in fed else {}),
        }
        for eid, rule in rules.items()
        if rule.category == "lighting" or eid in fed or eid in linked
    }
    on = {eid: switches.intervals(ch, now) for eid, ch in history.items()}
    category = {eid: rule.category for eid, rule in rules.items()}
    unfed = {eid: spans for eid, spans in on.items() if eid not in fed}
    for cat, pts in switches.category_series(unfed, watts, category).items():
        known[cat] = SumSeries(known[cat], StepSeries(pts)) if cat in known else StepSeries(pts)

    runs = appliance_runs(s, ha, start - timedelta(hours=1), now)
    allocations, events, floor = run(samples, known, s.always_on_w or ledger.state.floor_w, s.rules, tz, runs)

    # Only finalise samples old enough to have context on both sides.
    final = [a for a in allocations if a.at <= settle]
    final_events = [e for e in events if e.end <= settle]
    # The start of the window may cut a session short, so what was listed back then stays as it is.
    added = ledger.add(final, final_events, rates, amb, relist_from=start + RELIST_MARGIN)
    ledger.reprice(rates)
    if timeline is not None:
        # Days with no record yet take everything still in memory, so the first one doesn't start empty.
        recorded = set(timeline.days())
        new = [
            a for a in final if prev is None or a.at > prev or a.at.astimezone(tz).date().isoformat() not in recorded
        ]
        timeline.add(new, rates, [ledger.state.yesterday, ledger.state.today])
    if ledger.last_ts is not None:
        ledger.add_switches(on, watts, category, prev or start, ledger.last_ts, amb)
    if s.always_on_w is None:
        # Let the learned floor move slowly so one odd window can't swing it.
        prev = ledger.state.floor_w
        ledger.state.floor_w = floor if prev is None else 0.9 * prev + 0.1 * min(floor, prev * 1.5)

    recent = [a for a in allocations if a.at > samples[-1].at - timedelta(minutes=5)]
    cats = s.categories + sorted({x["category"] for x in linked.values()} - set(s.categories))
    power_now = {c: sum(a.parts.get(c, 0.0) for a in recent) / max(1, len(recent)) for c in cats}
    # What each measured device and the whole house drew over the same five minutes, for the topology view.
    devices_now = {e: sum(x.at(a.at) for a in recent) / len(recent) for e, x in each.items()} if recent else {}
    total_now = sum(a.total for a in recent) / len(recent) if recent else None
    day = ledger.state.today
    if day is not None:
        pub.publish(day, power_now, ledger.state.floor_w or floor, lag, s.tariff.standing_p_per_day)
        insights = analytics.insights(
            ledger.completed_days(),
            day,
            ledger.last_ts or settle,
            tz,
            s.tariff.standing_p_per_day,
            ledger.state.floor_w or floor,
        )
        lit = {eid: ch for eid, ch in history.items() if eid not in linked}  # a TV or computer isn't a light
        insights.update(live_insights(day, amb, lit, watts, ledger.state.light_steps))
        price = outlook.price_now(rates, planned, now)
        insights.update(price)
        if phone is not None:
            alerts.cheap_now(phone, price, s.tariff, now)
            if devices is not None:
                power_cuts(phone, ha, devices.upses(), now)
        pub.publish_insights(insights)
        if web is not None:
            as_of = allocations[-1].at if allocations else settle
            web.put(
                "live",
                views.live(day, power_now, as_of, insights, s.tariff.standing_p_per_day, now, devices_now, total_now),
            )
            if timeline is not None:
                web.put("days", {"days": timeline.days()})
    ledger.save()
    log.info("Added %d readings up to %s; %d events in window", added, settle.isoformat(), len(events))
    return lag


def appliance_runs(s, ha: HomeAssistant, start: datetime, end: datetime) -> list[tuple[datetime, str, str]]:
    """When each appliance that says it is running began a run, for naming its heating on the meter."""
    with_state = {a.state: (name, a.category) for name, a in s.house.appliances.items() if a.state}
    if not with_state:
        return []
    try:
        seen = ha.raw_history(sorted(with_state), start, end)
    except Exception as e:  # noqa: BLE001 - the heating is left unnamed this time
        log.warning("Could not read appliance states: %s", type(e).__name__)
        return []
    return [(t, *with_state[eid]) for eid, states in seen.items() if eid in with_state for t in run_starts(states)]


def power_cuts(phone: alerts.Alerts, ha: HomeAssistant, upses: list[dict], now: datetime) -> None:
    """Look at what each UPS did since the last poll, so a cut between polls isn't missed."""
    for u in upses:
        checked = phone.memo(f"power {u['status']}").get("checked")
        start = now - timedelta(minutes=10)
        if checked:
            start = max(datetime.fromisoformat(checked), now - timedelta(days=1))
        ids = [x for x in (u["status"], u["runtime"]) if x]
        try:
            seen = ha.raw_history(ids, start, now)
        except Exception as e:  # noqa: BLE001 - next poll looks back to the same point
            log.warning("Could not read the UPS: %s", type(e).__name__)
            continue
        alerts.power_cut(phone, u, seen.get(u["status"], []), seen.get(u["runtime"] or "", []), now)


def smart_charging(
    s, ha: HomeAssistant, ledger: Ledger, power, planned: list, start: datetime, now: datetime, tz
) -> list:
    """Cheap half hours the charger knows about before Octopus lists them. Slots to come are added to ``planned``."""
    try:
        states = ha.states()
        mode, text = smartcharge.entities(states)
        # Only a tariff with these slots makes the house cheap while the car charges.
        if mode is None or not any(fnmatch(x["entity_id"], s.house.dispatching) for x in states):
            return []
        modes = ha.raw_history([mode], start - timedelta(hours=1), now).get(mode, [])
        slots = smartcharge.used(power, modes, start, now)
        ledger.state.smart_slots = smartcharge.remember(ledger.state.smart_slots, slots, now)
        running = half_hour(now) in slots
        if modes and smartcharge.mode_at(sorted(modes), now) == smartcharge.SMART:
            for a, b in smartcharge.schedule(text, now, tz):
                if a > now or running:  # a slot that should be running but isn't may have been dropped
                    planned.append((max(a, now), b))
    except Exception as e:  # noqa: BLE001 - the bill will put the cost right
        log.warning("Could not read the charger's schedule: %s", type(e).__name__)
    return smartcharge.spans({datetime.fromisoformat(x) for x in ledger.state.smart_slots})


def house_cycle(
    house: HouseInsights,
    octo: Octopus,
    ledger: Ledger,
    pub: Publisher,
    now: datetime,
    web: Dashboard | None = None,
    watch: TariffWatch | None = None,
    phone: alerts.Alerts | None = None,
) -> None:
    house.refresh(octo, now)
    elec, gas = house.meter.complete_days("electricity"), house.meter.complete_days("gas")
    if watch is not None:
        watch.learn(elec)
    days = ledger.completed_days() + ([ledger.state.today] if ledger.state.today else [])
    insights = house.insights(days, now)
    ahead, picture = outlook.build(house, now)
    insights |= ahead
    saved = keep_backup(house.s.state_dir, house.rates.tz, phone, now)
    if saved:
        insights["last_backup"] = (saved["latest"], {k: v for k, v in saved.items() if k != "latest"})
    pub.publish_insights(insights)
    if phone is not None:
        temps, costs = house.temps(now), alerts.day_costs(elec, gas)
        alerts.base_load(phone, insights, now)
        if not house.meter.filling:
            alerts.weekly(phone, costs, temps, now)
            alerts.cold_spell(phone, picture.get("days") or [], costs, temps, now)
        if watch is not None:
            alerts.price_change(phone, watch.coming, watch.change, now)
    if web is not None:
        web.put("history", views.history(house, insights, days, now, picture, ledger.state.lights, watch, saved))
        if house.devices is not None:
            web.put("devices", house.devices.view())


def keep_backup(state_dir, tz, phone: alerts.Alerts | None, now: datetime) -> dict | None:
    """Make tonight's backup if it is due, and speak up if backups are in trouble. Returns how they stand."""
    problem = None
    try:
        backup.make(state_dir, now, tz)
    except (OSError, backup.BackupError) as e:
        log.exception("Could not make a backup")
        problem = str(e) if isinstance(e, backup.BackupError) else "The backup couldn't be written. Is the disk full?"
    state = backup.status(state_dir)
    problem = problem or backup.trouble(state, now)
    if phone is not None and problem:
        # Keyed on the problem, so a second one isn't hidden behind the first.
        phone.offer("backup", problem, "Wattson's backups need a look", problem, now, timedelta(days=3))
    elif phone is not None:
        phone.over("backup")
    return state


def live_insights(day, amb: Ambient, history: dict, watts: dict, steps: list[dict]) -> dict:
    """Sensors that describe the present: outdoor temperature and which lights are on."""
    latest = amb.weather.latest if amb.weather else None
    seen = switches.seen(steps)
    temp = latest.temp_c if latest else None
    lights = {
        eid: {
            "on": bool(ch and max(ch, key=lambda c: c[0])[1]),
            "watts": round(watts[eid]) if eid in watts else None,
            "switchings_seen": seen[eid],
            **day.switches.get(eid, {}),
        }
        for eid, ch in sorted(history.items())
    }
    return {
        "outdoor_temperature": (
            None if temp is None else round(temp, 1),
            {
                "min_today": day.temp_min,
                "max_today": day.temp_max,
                "mean_today": None if day.temp_mean is None else round(day.temp_mean, 1),
                "outdoor_lux": None if latest is None or latest.lux is None else round(latest.lux),
            },
        ),
        "lights_on": (sum(1 for x in lights.values() if x["on"]), {"lights": lights}),
    }


def locate(s, tempest: Tempest | TempestListener | None, ha: HomeAssistant) -> tuple[float | None, float | None]:
    """Where the house is: from config, else the Tempest station, else Home Assistant."""
    if s.latitude is not None and s.longitude is not None:
        return s.latitude, s.longitude
    if tempest is not None and tempest.latitude is not None:
        return tempest.latitude, tempest.longitude
    try:
        cfg = ha.config()
        return cfg.get("latitude"), cfg.get("longitude")
    except Exception:  # noqa: BLE001 - daylight figures are optional
        log.warning("No location: daylight figures are off. Set location in config.yaml.")
        return None, None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the secret heartbeat URL
    log.info("%s", version.line())
    s = config.load()
    tz = ZoneInfo(s.timezone)
    octo = Octopus(s.octopus_api_key, s.octopus_account)
    octo.discover()
    periods = []
    if octo.tariff_code:
        try:
            periods = fetch_rates(octo.http, octo.tariff_code, datetime.now(UTC) - timedelta(days=2))
        except Exception:  # noqa: BLE001 - rates are optional, fall back to config
            log.exception("Could not fetch tariff rates")
    rates = Rates(s.tariff, tz, periods)
    ha = HomeAssistant(s.ha_url, s.ha_token)
    watch = TariffWatch(s.state_dir / "tariff.json", s.tariff, rates, tz)
    phone = alerts.Alerts(
        s.alerts,
        lambda title, message, tag: ha.notify(s.alerts.notify, title, message, tag, s.alerts.link),
        s.state_dir / "alerts.json",
        tz,
    )
    watch_due = 0.0
    tempest = None
    if s.tempest_local:
        tempest = TempestListener()
        tempest.start()
    elif s.tempest_token:
        tempest = Tempest(s.tempest_token, s.tempest_stations)
        try:
            tempest.discover()
        except Exception:  # noqa: BLE001 - weather is optional
            log.exception("Could not find Tempest stations; carrying on without weather")
            tempest = None
    lat, lon = locate(s, tempest, ha)
    amb = Ambient(tz, lat, lon, heating_base_c=s.heating_base_c)
    wbuf = WeatherBuffer()
    ledger = Ledger(s.state_dir / "state.json", tz)
    house_due = 0.0
    timeline = web = devices = None
    if s.dashboard.port:
        timeline = Timeline(s.state_dir / "days", tz)
        timeline.prune()
        devices = DeviceStore(s.state_dir / "devices.json", s.known_loads, s.categories)
        s.known_loads, s.category_labels = devices.loads(), devices.labels()
        web = Dashboard(s.dashboard.host, s.dashboard.port, timeline, devices, s.dashboard.editable, s.dashboard.names)
        web.put("about", version.about())
        web.put("days", {"days": timeline.days()})  # there to see even if no reading comes
        show_freshness(web, ledger, s)
        web.start()
    meter, stats = MeterStore(s.state_dir / "meter.json", tz), HAStats(s.ha_url, s.ha_token)
    feed = MeterFeed(ha, web, tz) if web is not None else None
    house = HouseInsights(s, meter, stats, rates, lat, lon, ha, timeline, devices)
    pub = Publisher(s)
    pub.connect()

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    rates_day = datetime.now(UTC).date()
    buf = Buffer()
    while not stop:
        try:
            if time.monotonic() >= watch_due:
                watch_due = time.monotonic() + 1800
                try:
                    watch.follow(ha.states(), datetime.now(UTC))
                except Exception as e:  # noqa: BLE001 - the prices it has will do for now
                    log.warning("Could not read prices from Home Assistant: %s", type(e).__name__)
            if datetime.now(UTC).date() != rates_day and octo.tariff_code and not watch.following:
                rates.update(fetch_rates(octo.http, octo.tariff_code, datetime.now(UTC) - timedelta(days=2)))
                rates_day = datetime.now(UTC).date()
            lag = cycle(s, octo, ha, ledger, pub, rates, buf, amb, tempest, wbuf, timeline, web, devices, phone)
            ok, msg = heartbeat.status(lag, s.max_lag_minutes, pub.connected)
            heartbeat.beat(octo.http, s.heartbeat_url, ok, msg, lag)
            if time.monotonic() >= house_due:
                house_due = time.monotonic() + 3600
                try:
                    house_cycle(house, octo, ledger, pub, datetime.now(UTC), web, watch, phone)
                    if house.meter.filling:
                        house_due = 0.0  # every poll until the past has been fetched
                except Exception:  # noqa: BLE001 - the live breakdown matters more
                    log.exception("Could not work out the household insights")
        except Exception as e:  # noqa: BLE001 - keep the service alive; next poll retries
            log.exception("Poll failed")
            heartbeat.beat(octo.http, s.heartbeat_url, False, f"Poll failed: {type(e).__name__}")
        for second in range(s.poll_minutes * 60):
            if stop:
                break
            if feed is not None and second % 60 == 0:
                feed.refresh(datetime.now(UTC))
            time.sleep(1)
    if isinstance(tempest, TempestListener):
        tempest.close()
    if web is not None:
        web.close()
    pub.close()


if __name__ == "__main__":
    main()
