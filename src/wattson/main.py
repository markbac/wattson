"""Polling loop: fetch new readings, allocate them, update the day's totals, publish."""

from __future__ import annotations

import logging
import signal
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, heartbeat
from .allocate import run
from .homeassistant import HomeAssistant
from .ledger import Ledger
from .models import Sample
from .octopus import Octopus
from .publish import Publisher
from .tariff import Rates, fetch_rates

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


def cycle(
    s, octo: Octopus, ha: HomeAssistant, ledger: Ledger, pub: Publisher, rates: Rates, buf: Buffer
) -> float | None:
    """Run one poll. Returns the age of the newest meter reading in minutes, or None if there are none."""
    tz = ZoneInfo(s.timezone)
    now = datetime.now(UTC)
    fetch_from = (buf.end - OVERLAP) if buf.end else (now - BUFFER)
    samples = buf.extend(octo.telemetry(fetch_from, now), now)
    if not samples:
        log.info("No readings yet")
        return None
    start = samples[0].at
    lag = (now - samples[-1].at).total_seconds() / 60

    known = ha.known_series(s.known_loads, start - timedelta(hours=1), now)
    allocations, events, floor = run(samples, known, s.always_on_w or ledger.state.floor_w, s.rules, tz)

    # Only finalise samples old enough to have context on both sides.
    settle = samples[-1].at - timedelta(minutes=s.settle_minutes)
    final = [a for a in allocations if a.at <= settle]
    final_events = [e for e in events if e.end <= settle]
    added = ledger.add(final, final_events, rates)
    if s.always_on_w is None:
        # Let the learned floor move slowly so one odd window can't swing it.
        prev = ledger.state.floor_w
        ledger.state.floor_w = floor if prev is None else 0.9 * prev + 0.1 * min(floor, prev * 1.5)

    recent = [a for a in allocations if a.at > samples[-1].at - timedelta(minutes=5)]
    power_now = {c: sum(a.parts.get(c, 0.0) for a in recent) / max(1, len(recent)) for c in s.categories}
    day = ledger.state.today
    if day is not None:
        pub.publish(day, power_now, ledger.state.floor_w or floor, lag, s.tariff.standing_p_per_day)
    ledger.save()
    log.info("Added %d readings up to %s; %d events in window", added, settle.isoformat(), len(events))
    return lag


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
    ledger = Ledger(s.state_dir / "state.json", tz)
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
            lag = cycle(s, octo, ha, ledger, pub, rates, buf)
            ok, msg = heartbeat.status(lag, s.max_lag_minutes, pub.connected)
            heartbeat.beat(octo.http, s.heartbeat_url, ok, msg, lag)
        except Exception as e:  # noqa: BLE001 - keep the service alive; next poll retries
            log.exception("Poll failed")
            heartbeat.beat(octo.http, s.heartbeat_url, False, f"Poll failed: {type(e).__name__}")
        for _ in range(s.poll_minutes * 60):
            if stop:
                break
            time.sleep(1)
    pub.close()


if __name__ == "__main__":
    main()
