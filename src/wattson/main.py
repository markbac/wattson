"""Polling loop: fetch new readings, allocate them, update the day's totals, publish."""

from __future__ import annotations

import logging
import signal
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import analytics, config, heartbeat, outlook, switches, views
from .allocate import StepSeries, SumSeries, run
from .ambient import Ambient
from .devices import DeviceStore
from .hastats import HAStats
from .homeassistant import HomeAssistant
from .house import HouseInsights
from .ledger import Ledger
from .meter import MeterStore
from .models import Sample
from .octopus import Octopus
from .publish import Publisher
from .tariff import Rates, fetch_rates
from .tempest import Reading, Tempest, TempestListener, Weather
from .timeline import Timeline
from .web import Dashboard

log = logging.getLogger("wattson")

BUFFER = timedelta(hours=12)  # readings kept in memory so long loads are seen whole
OVERLAP = timedelta(minutes=15)  # re-fetch this much in case late readings arrive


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
) -> float | None:
    """Run one poll. Returns the age of the newest meter reading in minutes, or None if there are none."""
    tz = ZoneInfo(s.timezone)
    amb = amb or Ambient(tz, heating_base_c=s.heating_base_c)
    now = datetime.now(UTC)
    fetch_from = (buf.end - OVERLAP) if buf.end else (now - BUFFER)
    samples = buf.extend(octo.telemetry(fetch_from, now), now)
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
    if s.house.dispatching:
        rates.set_dispatches(ha.dispatches(s.house.dispatching, now, planned))

    if devices is not None:  # categories may have been changed on the dashboard since the last poll
        s.known_loads, s.category_labels = devices.loads(), devices.labels()
    known = ha.known_series(s.known_loads, start - timedelta(hours=1), now)

    # Lights and other switched loads: learn each one's wattage from new switchings, then take it out.
    rules = ha.switched_entities(s.switched_loads)
    history = ha.on_off_history(sorted(rules), start - timedelta(hours=1), now)
    ledger.state.light_steps = switches.remember(
        ledger.state.light_steps, switches.steps(samples, history, prev, settle)
    )
    fixed = {eid: rule.watts for eid, rule in rules.items() if rule.watts is not None}
    watts = {**switches.estimate_all(ledger.state.light_steps, fixed), **fixed}
    watts = {eid: w for eid, w in watts.items() if eid in rules and w}
    ledger.state.lights = {
        eid: {
            "name": getattr(ha, "names", {}).get(eid, eid),
            "watts": round(watts.get(eid, rule.assumed_watts), 1),
            "source": "set" if eid in fixed else "learned" if eid in watts else "assumed",
        }
        for eid, rule in rules.items()
        if rule.category == "lighting"
    }
    on = {eid: switches.intervals(ch, now) for eid, ch in history.items()}
    category = {eid: rule.category for eid, rule in rules.items()}
    for cat, pts in switches.category_series(on, watts, category).items():
        known[cat] = SumSeries(known[cat], StepSeries(pts)) if cat in known else StepSeries(pts)

    allocations, events, floor = run(samples, known, s.always_on_w or ledger.state.floor_w, s.rules, tz)

    # Only finalise samples old enough to have context on both sides.
    final = [a for a in allocations if a.at <= settle]
    final_events = [e for e in events if e.end <= settle]
    added = ledger.add(final, final_events, rates, amb)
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
    power_now = {c: sum(a.parts.get(c, 0.0) for a in recent) / max(1, len(recent)) for c in s.categories}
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
        insights.update(live_insights(day, amb, history, watts, ledger.state.light_steps))
        insights.update(outlook.price_now(rates, planned, now))
        pub.publish_insights(insights)
        if web is not None:
            as_of = allocations[-1].at if allocations else settle
            web.put("live", views.live(day, power_now, as_of, insights, s.tariff.standing_p_per_day, now))
            if timeline is not None:
                web.put("days", {"days": timeline.days()})
    ledger.save()
    log.info("Added %d readings up to %s; %d events in window", added, settle.isoformat(), len(events))
    return lag


def house_cycle(
    house: HouseInsights, octo: Octopus, ledger: Ledger, pub: Publisher, now: datetime, web: Dashboard | None = None
) -> None:
    house.refresh(octo, now)
    days = ledger.completed_days() + ([ledger.state.today] if ledger.state.today else [])
    insights = house.insights(days, now)
    ahead, picture = outlook.build(house, now)
    insights |= ahead
    pub.publish_insights(insights)
    if web is not None:
        web.put("history", views.history(house, insights, days, now, picture, ledger.state.lights))
        if house.devices is not None:
            web.put("devices", house.devices.view())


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
        web.start()
    meter, stats = MeterStore(s.state_dir / "meter.json", tz), HAStats(s.ha_url, s.ha_token)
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
            if datetime.now(UTC).date() != rates_day and octo.tariff_code:
                rates.update(fetch_rates(octo.http, octo.tariff_code, datetime.now(UTC) - timedelta(days=2)))
                rates_day = datetime.now(UTC).date()
            lag = cycle(s, octo, ha, ledger, pub, rates, buf, amb, tempest, wbuf, timeline, web, devices)
            ok, msg = heartbeat.status(lag, s.max_lag_minutes, pub.connected)
            heartbeat.beat(octo.http, s.heartbeat_url, ok, msg, lag)
            if time.monotonic() >= house_due:
                house_due = time.monotonic() + 3600
                try:
                    house_cycle(house, octo, ledger, pub, datetime.now(UTC), web)
                    if house.meter.filling:
                        house_due = 0.0  # every poll until the past has been fetched
                except Exception:  # noqa: BLE001 - the live breakdown matters more
                    log.exception("Could not work out the household insights")
        except Exception as e:  # noqa: BLE001 - keep the service alive; next poll retries
            log.exception("Poll failed")
            heartbeat.beat(octo.http, s.heartbeat_url, False, f"Poll failed: {type(e).__name__}")
        for _ in range(s.poll_minutes * 60):
            if stop:
                break
            time.sleep(1)
    if isinstance(tempest, TempestListener):
        tempest.close()
    if web is not None:
        web.close()
    pub.close()


if __name__ == "__main__":
    main()
