"""Which car was charging, for homes where more than one shares the charger.

The meter and the charger only see power. A charging app that knows the cars, such as ohme-car-selector
(https://github.com/markbac/ohme-car-selector), records which one was plugged in and when. Those times are
matched to the half hours Octopus billed as car charging, so energy and cost per car add up to the bill.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from .octopus import HalfHour

log = logging.getLogger(__name__)
HALF = timedelta(minutes=30)
FIRST_DAYS = 400  # how far back to ask the first time; after that a week, as a car can be corrected afterwards
LATER_DAYS = 7


@dataclass(frozen=True, slots=True)
class Session:
    """One stay on the charger."""

    start: datetime
    end: datetime
    car: str


def read_sessions(data: dict) -> list[Session]:
    """The home sessions with a known car in the charging app's history."""
    out = []
    for s in data["sessions"]:
        end = s.get("end_ts") or s.get("last_seen")  # one still going has no end yet
        if s.get("kind", "home") != "home" or not s.get("car") or not s.get("start_ts") or not end:
            continue
        start, end = datetime.fromtimestamp(s["start_ts"], UTC), datetime.fromtimestamp(end, UTC)
        if end > start:
            out.append(Session(start, end, str(s["car"])))
    return out


class CarLog:
    """The sessions, kept in a file so that a charging app that is down or has been reset loses nothing."""

    def __init__(self, path: Path, url: str, http: httpx.Client | None = None):
        self.path, self.url = path, url.rstrip("/")
        self.http = http or httpx.Client(timeout=20)
        self._asked = False
        self._sessions: dict[datetime, Session] = {}
        if path.exists():
            for a, b, car in json.loads(path.read_text(encoding="utf-8")):
                s = Session(datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC), car)
                self._sessions[s.start] = s

    @property
    def sessions(self) -> list[Session]:
        return [self._sessions[t] for t in sorted(self._sessions)]

    def refresh(self) -> None:
        r = self.http.get(f"{self.url}/api/history", params={"days": LATER_DAYS if self._asked else FIRST_DAYS})
        r.raise_for_status()
        new = {s.start: s for s in read_sessions(r.json())}
        self._asked = True
        if any(self._sessions.get(t) != s for t, s in new.items()):
            self._sessions |= new
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        rows = [[s.start.timestamp(), s.end.timestamp(), s.car] for s in self.sessions]
        tmp.write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)


def match(rows: Iterable[HalfHour], sessions: list[Session]) -> dict[datetime, Session]:
    """The session behind each half hour of car charging. If the cars were swapped within one, it goes to the
    car that was plugged in for more of it. Half hours with no session are left out."""
    out = {}
    first = 0
    for r in sorted((r for r in rows if r.ev_kwh > 0), key=lambda r: r.at):
        end = r.at + HALF
        while first < len(sessions) and sessions[first].end <= r.at:
            first += 1
        best, most = None, timedelta(0)
        for s in sessions[first:]:
            if s.start >= end:
                break
            shared = min(end, s.end) - max(r.at, s.start)
            if shared > most:
                best, most = s, shared
        if best is not None:
            out[r.at] = best
    return out


def charges(rows: Iterable[HalfHour], matched: dict[datetime, Session]) -> list[dict]:
    """Each stay that Octopus billed for: whose, when, energy and cost. Oldest first."""
    totals: dict[Session, list[float]] = {}
    for r in rows:
        if (s := matched.get(r.at)) is not None:
            t = totals.setdefault(s, [0.0, 0.0])
            t[0] += r.ev_kwh
            t[1] += r.ev_pence
    return [
        {
            "car": s.car,
            "start": s.start.isoformat(timespec="seconds"),
            "end": s.end.isoformat(timespec="seconds"),
            "kwh": round(kwh, 2),
            "gbp": round(pence / 100, 2),
        }
        for s, (kwh, pence) in sorted(totals.items(), key=lambda x: x[0].start)
        if kwh >= 0.05
    ]
