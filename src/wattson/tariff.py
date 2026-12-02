"""Unit rates: from the Octopus public products API when possible, else a configured time-of-day tariff."""

from __future__ import annotations

import bisect
import logging
from datetime import UTC, datetime, time, tzinfo

import httpx

from . import api
from .config import Tariff

log = logging.getLogger(__name__)


def _parse(ts: str | None) -> datetime:
    if not ts:
        return datetime(2100, 1, 1, tzinfo=UTC)
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def product_code(tariff_code: str) -> str:
    """E-1R-INTELLI-VAR-24-10-29-G -> INTELLI-VAR-24-10-29"""
    parts = tariff_code.split("-")
    return "-".join(parts[2:-1])


class Rates:
    def __init__(self, fallback: Tariff, tz: tzinfo, periods: list[tuple[datetime, datetime, float]] | None = None):
        self.fallback = fallback
        self.tz = tz
        self.update(periods or [])

    def update(self, periods: list[tuple[datetime, datetime, float]]) -> None:
        self.periods = sorted(periods)
        self._starts = [p[0] for p in self.periods]

    def pence(self, t: datetime) -> float:
        i = bisect.bisect_right(self._starts, t) - 1
        if i >= 0 and self.periods[i][1] > t:
            return self.periods[i][2]
        return self._fallback(t)

    def _fallback(self, t: datetime) -> float:
        local = t.astimezone(self.tz).time()
        start = time.fromisoformat(self.fallback.offpeak_start)
        end = time.fromisoformat(self.fallback.offpeak_end)
        cheap = local >= start or local < end if start > end else start <= local < end
        return self.fallback.offpeak_p if cheap else self.fallback.peak_p

    def is_offpeak(self, t: datetime) -> bool:
        return self.pence(t) < (self.fallback.peak_p + self.fallback.offpeak_p) / 2


def fetch_rates(client: httpx.Client, tariff_code: str, since: datetime) -> list[tuple[datetime, datetime, float]]:
    path = f"/v1/products/{product_code(tariff_code)}/electricity-tariffs/{tariff_code}/standard-unit-rates/"
    params = {"period_from": since.astimezone(UTC).isoformat(), "page_size": 1500}
    out = []
    while path:
        r = api.request(client, "GET", path, params=params, timeout=30)
        r.raise_for_status()
        body = r.json()
        out += [(_parse(x["valid_from"]), _parse(x["valid_to"]), float(x["value_inc_vat"])) for x in body["results"]]
        # "next" is a full URL; keep only its path so later pages can fall back too.
        path = httpx.URL(body["next"]).raw_path.decode() if body.get("next") else None
        params = None
    if not out:
        log.warning("No published rates for %s; using the configured tariff", tariff_code)
    return out
