"""Polling loop: fetch new readings, allocate them, update the day's totals, publish."""

from __future__ import annotations

import logging
import signal
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config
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


def cycle(s, octo: Octopus, ha: HomeAssistant, ledger: Ledger, pub: Publisher, rates: Rates, buf: Buffer) -> None:
    tz = ZoneInfo(s.timezone)
    now = datetime.now(UTC)
    fetch_from = (buf.end - OVERLAP) if buf.end else (now - BUFFER)
    samples = buf.extend(octo.telemetry(fetch_from, now), now)
    if not samples:
        log.info("No readings yet")
        return
    start = samples[0].at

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
        lag = (now - samples[-1].at).total_seconds() / 60
        pub.publish(day, power_now, ledger.state.floor_w or floor, lag, s.tariff.standing_p_per_day)
    ledger.save()
    log.info("Added %d readings up to %s; %d events in window", added, settle.isoformat(), len(events))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
            cycle(s, octo, ha, ledger, pub, rates, buf)
        except Exception:  # noqa: BLE001 - keep the service alive; next poll retries
            log.exception("Poll failed")
        for _ in range(s.poll_minutes * 60):
            if stop:
                break
            time.sleep(1)
    pub.close()


if __name__ == "__main__":
    main()
