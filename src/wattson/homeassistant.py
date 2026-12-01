"""Read the history of known-load power sensors from Home Assistant's REST API."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from .allocate import StepSeries
from .config import KnownLoad

log = logging.getLogger(__name__)


class HomeAssistant:
    def __init__(self, url: str, token: str, client: httpx.Client | None = None):
        self._url = url
        self._client = client or httpx.Client(timeout=30, headers={"Authorization": f"Bearer {token}"})

    def known_series(self, loads: list[KnownLoad], start: datetime, end: datetime) -> dict[str, StepSeries]:
        """Return one StepSeries in watts per category (loads sharing a category are summed)."""
        if not loads:
            return {}
        ids = ",".join(k.entity_id for k in loads)
        r = self._client.get(
            f"{self._url}/api/history/period/{start.astimezone(UTC).isoformat()}",
            params={
                "end_time": end.astimezone(UTC).isoformat(),
                "filter_entity_id": ids,
                "minimal_response": "",
                "no_attributes": "",
            },
        )
        r.raise_for_status()
        by_entity: dict[str, list[tuple[datetime, float]]] = {}
        for history in r.json():
            if not history:
                continue
            eid = history[0]["entity_id"]
            pts = []
            for st in history:
                try:
                    v = float(st["state"])
                except (TypeError, ValueError):
                    v = 0.0  # unavailable/unknown counts as zero load
                pts.append((datetime.fromisoformat(st.get("last_changed") or st["lu"]), v))
            by_entity[eid] = pts

        grouped: dict[str, list[list[tuple[datetime, float]]]] = {}
        for load in loads:
            pts = by_entity.get(load.entity_id)
            if pts is None:
                log.warning("No history for %s", load.entity_id)
                continue
            scale = 1000.0 if load.unit.lower() == "kw" else 1.0
            grouped.setdefault(load.category, []).append([(t, v * scale) for t, v in pts])

        out = {}
        for category, series_list in grouped.items():
            if len(series_list) == 1:
                out[category] = StepSeries(series_list[0])
            else:
                parts = [StepSeries(s) for s in series_list]
                times = sorted({t for s in series_list for t, _ in s})
                out[category] = StepSeries([(t, sum(p.at(t) for p in parts)) for t in times])
        return out
