"""Hourly long-term statistics and weather forecasts from Home Assistant.

Home Assistant keeps hourly statistics for good, so insights can draw on months of temperatures from day one.
They are only available over its WebSocket API.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta, tzinfo

import httpx
from websockets.sync.client import connect

log = logging.getLogger(__name__)
HOUR = timedelta(hours=1)


class StatsError(RuntimeError):
    pass


class HAStats:
    """Hourly values per entity, kept in memory and topped up on each refresh."""

    def __init__(self, url: str, token: str, client: httpx.Client | None = None, connector=connect):
        self._url = url
        self._token = token
        self._connect = connector
        self._client = client or httpx.Client(timeout=30, headers={"Authorization": f"Bearer {token}"})
        self.means: dict[str, dict[datetime, float]] = {}
        self.changes: dict[str, dict[datetime, float]] = {}

    def registries(self) -> tuple[list[dict], list[dict], list[dict]]:
        """Home Assistant's entities, devices and areas."""
        kinds = ("entity", "device", "area")
        return tuple(self._ask([{"type": f"config/{k}_registry/list"} for k in kinds]))

    def _fetch(self, ids: list[str], start: datetime) -> dict[str, list[dict]]:
        (result,) = self._ask(
            [
                {
                    "type": "recorder/statistics_during_period",
                    "start_time": start.astimezone(UTC).isoformat(),
                    "statistic_ids": ids,
                    "period": "hour",
                    "types": ["mean", "change"],
                }
            ]
        )
        return result

    def _ask(self, requests: list[dict]) -> list:
        ws_url = "ws" + self._url.removeprefix("http") + "/api/websocket"
        with self._connect(ws_url, max_size=2**26, open_timeout=20) as ws:
            ws.recv(timeout=20)  # auth_required
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            if json.loads(ws.recv(timeout=20)).get("type") != "auth_ok":
                raise StatsError("Home Assistant refused the token")
            out = []
            for i, request in enumerate(requests, 1):
                ws.send(json.dumps({"id": i, **request}))
                msg = json.loads(ws.recv(timeout=60))
                if not msg.get("success"):
                    raise StatsError((msg.get("error") or {}).get("message", f"{request['type']} failed"))
                out.append(msg["result"])
            return out

    def refresh(self, ids: list[str], now: datetime, history: timedelta = timedelta(days=400)) -> None:
        new = [i for i in ids if i not in self.means]
        known = [i for i in ids if i in self.means]
        for group, start in ((new, now - history), (known, now - timedelta(days=2))):
            if not group:
                continue
            result = self._fetch(group, start)
            for eid in group:
                means, changes = self.means.setdefault(eid, {}), self.changes.setdefault(eid, {})
                for row in result.get(eid) or []:
                    t = datetime.fromtimestamp(row["start"] / 1000, UTC)
                    if row.get("mean") is not None:
                        means[t] = float(row["mean"])
                    if row.get("change") is not None:
                        changes[t] = float(row["change"])
                if not means and not changes:
                    log.warning("No long-term statistics for %s", eid)

    def forecast(self, entity_id: str, tz: tzinfo) -> dict[date, float]:
        """Forecast mean temperature for each coming day."""
        r = self._client.post(
            f"{self._url}/api/services/weather/get_forecasts",
            params={"return_response": ""},
            json={"entity_id": entity_id, "type": "daily"},
        )
        r.raise_for_status()
        out = {}
        for f in r.json()["service_response"].get(entity_id, {}).get("forecast") or []:
            hi, lo = f.get("temperature"), f.get("templow")
            if hi is not None:
                d = datetime.fromisoformat(f["datetime"]).astimezone(tz).date()
                out[d] = (hi + lo) / 2 if lo is not None else hi
        return out
