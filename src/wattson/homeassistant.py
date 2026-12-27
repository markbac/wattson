"""Read sensor and switch history from Home Assistant's REST API."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from fnmatch import fnmatch

import httpx

from .allocate import StepSeries
from .config import KnownLoad, SwitchedLoad, watts_each
from .switches import Changes

log = logging.getLogger(__name__)
# States that mean a thing is drawing power: a light or switch, a TV playing or paused, a computer on the network.
ON = {"on", "playing", "paused", "idle", "buffering", "home", "heat", "heating"}


def sum_series(series_list: list[list[tuple[datetime, float]]]) -> StepSeries:
    """Add step series together."""
    if len(series_list) == 1:
        return StepSeries(series_list[0])
    parts = [StepSeries(s) for s in series_list]
    times = sorted({t for s in series_list for t, _ in s})
    return StepSeries([(t, sum(p.at(t) for p in parts)) for t in times])


class HomeAssistant:
    def __init__(self, url: str, token: str, client: httpx.Client | None = None):
        self._url = url
        self.names: dict[str, str] = {}  # of the switched entities last found
        self._client = client or httpx.Client(timeout=30, headers={"Authorization": f"Bearer {token}"})

    def config(self) -> dict:
        r = self._client.get(f"{self._url}/api/config")
        r.raise_for_status()
        return r.json()

    def _history(self, ids: list[str], start: datetime, end: datetime) -> dict[str, list[tuple[datetime, str]]]:
        r = self._client.get(
            f"{self._url}/api/history/period/{start.astimezone(UTC).isoformat()}",
            params={
                "end_time": end.astimezone(UTC).isoformat(),
                "filter_entity_id": ",".join(ids),
                "minimal_response": "",
                "no_attributes": "",
            },
        )
        r.raise_for_status()
        out = {}
        for history in r.json():
            if history:
                out[history[0]["entity_id"]] = [
                    (datetime.fromisoformat(st.get("last_changed") or st["lu"]), st["state"]) for st in history
                ]
        return out

    def known_series(
        self, loads: list[KnownLoad], start: datetime, end: datetime, each: dict[str, StepSeries] | None = None
    ) -> dict[str, StepSeries]:
        """Return one StepSeries in watts per category (loads sharing a category are summed).
        Given ``each``, also fills it with every load's own series, by entity."""
        if not loads:
            return {}
        by_entity = self._history([k.entity_id for k in loads], start, end)
        grouped: dict[str, list[list[tuple[datetime, float]]]] = {}
        for load in loads:
            hist = by_entity.get(load.entity_id)
            if hist is None and load.offline_w is None:
                log.warning("No history for %s", load.entity_id)
                continue
            scale = watts_each(load.unit, load.full_w)
            if scale is None:
                log.warning("%s isn't in watts", load.entity_id)
                continue
            away = load.offline_w or 0.0  # its power while unavailable or unknown
            pts = []
            for t, state in hist or []:
                try:
                    pts.append((t, float(state) * scale))
                except (TypeError, ValueError):
                    pts.append((t, away))
            if away and (not pts or min(pts)[0] > start):  # nothing is known from before its first reading
                pts.append((start, away))
            grouped.setdefault(load.category, []).append(pts)
            if each is not None and pts:
                each[load.entity_id] = StepSeries(pts)
        return {category: sum_series(lists) for category, lists in grouped.items()}

    def switched_entities(self, loads: list[SwitchedLoad]) -> dict[str, SwitchedLoad]:
        """Entities matching the configured patterns, each with the rule that matched it first.
        Groups (entities that list members) are skipped so their lights aren't counted twice."""
        if not loads:
            return {}
        r = self._client.get(f"{self._url}/api/states")
        r.raise_for_status()
        out = {}
        for st in r.json():
            eid = st["entity_id"]
            if "entity_id" in (st.get("attributes") or {}):
                continue
            rule = next((x for x in loads if x.matches(eid)), None)
            if rule is not None:
                out[eid] = rule
                self.names[eid] = str((st.get("attributes") or {}).get("friendly_name") or eid).strip()
        return out

    def notify(self, service: str, title: str, message: str, tag: str, link: str | None = None) -> None:
        """Send a message to a phone. One with the same tag replaces the last."""
        data = {"tag": tag} | ({"url": link, "clickAction": link} if link else {})
        body = {"title": title, "message": message, "data": data}
        self._client.post(f"{self._url}/api/services/notify/{service}", json=body).raise_for_status()

    def states(self) -> list[dict]:
        r = self._client.get(f"{self._url}/api/states")
        r.raise_for_status()
        return r.json()

    def state(self, entity_id: str) -> dict:
        r = self._client.get(f"{self._url}/api/states/{entity_id}")
        r.raise_for_status()
        return r.json()

    def raw_history(self, ids: list[str], start: datetime, end: datetime) -> dict[str, list[tuple[datetime, str]]]:
        """Each entity's states as Home Assistant has them, oldest first."""
        return self._history(ids, start, end) if ids else {}

    def dispatches(
        self, pattern: str, now: datetime, planned: list[tuple[datetime, datetime]] | None = None
    ) -> list[tuple[datetime, datetime]]:
        """Smart-charging slots that have run or are running, from the Octopus Energy integration.
        Slots still to come are added to ``planned``."""
        r = self._client.get(f"{self._url}/api/states")
        r.raise_for_status()
        out = []
        for st in r.json():
            if not fnmatch(st["entity_id"], pattern):
                continue
            attrs = st.get("attributes") or {}
            for key in ("completed_dispatches", "started_dispatches", "planned_dispatches"):
                for d in attrs.get(key) or []:
                    a, b = datetime.fromisoformat(str(d["start"])), datetime.fromisoformat(str(d["end"]))
                    # A planned slot can still be cancelled, so it only counts once it is under way.
                    if key != "planned_dispatches" or a <= now < b:
                        out.append((a, b))
                    elif planned is not None and a > now:
                        planned.append((a, b))
        return out

    def on_off_history(self, ids: list[str], start: datetime, end: datetime) -> dict[str, Changes]:
        """Each entity's state changes as (time, is on), with None while it is unavailable or unknown.
        A TV showing its home screen ("idle") is on; one on standby or a computer not on the network is off."""
        if not ids:
            return {}
        hist = self._history(ids, start, end)
        return {
            eid: [(t, None if state in ("unavailable", "unknown") else state in ON) for t, state in pts]
            for eid, pts in hist.items()
        }
