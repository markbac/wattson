"""A small, quick view of the meters for wall displays, at /api/meter.json on the dashboard.

The breakdown is worked out every few minutes. This passes on what Home Assistant's Octopus Energy integration has,
every minute: the electricity in use now, and today's use and cost of both fuels.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, tzinfo
from fnmatch import fnmatch
from math import isfinite

import httpx

from .homeassistant import HomeAssistant
from .web import Dashboard

log = logging.getLogger(__name__)
ELEC = "sensor.octopus_energy_electricity_*_current_"
GAS = "sensor.octopus_energy_gas_*_current_"
LOOK_AGAIN = 30  # reads between searches for the sensors
SENSORS = {
    "elec_w": ELEC + "demand",
    "elec_kwh": ELEC + "accumulative_consumption",
    "elec_gbp": ELEC + "accumulative_cost",
    "gas_kwh": GAS + "accumulative_consumption_kwh",
    "gas_gbp": GAS + "accumulative_cost",
}


def find(states: list[dict]) -> dict[str, dict]:
    """The state behind each of SENSORS, leaving out meters that measure export."""
    out: dict[str, dict] = {}
    for s in states:
        eid = s["entity_id"]
        if "export" in eid or str((s.get("attributes") or {}).get("is_export")).lower() == "true":
            continue
        for name, pattern in SENSORS.items():
            if fnmatch(eid, pattern):
                out.setdefault(name, s)
    return out


def _value(s: dict | None, digits: int | None = None) -> float | None:
    try:
        value = float(s["state"]) if s else None
    except ValueError:  # unavailable or unknown
        return None
    return round(value, digits) if value is not None and isfinite(value) else None


def _today(s: dict | None, now: datetime, tz: tzinfo) -> float | None:
    """A running total, unless it is still yesterday's."""
    reset = ((s or {}).get("attributes") or {}).get("last_reset")
    if not reset or datetime.fromisoformat(str(reset)).astimezone(tz).date() != now.astimezone(tz).date():
        return None
    return _value(s, 2)


def _unix(s: dict | None, *keys: str) -> int | None:
    when = next((s[k] for k in keys if s.get(k)), None) if s else None
    return int(datetime.fromisoformat(when).timestamp()) if when else None


def _late(s: dict | None, now: datetime, tz: tzinfo) -> bool:
    """Whether a half hour is missing before the newest one. What was used in it is then added to a later one,
    so the day's kWh is right but its cost may be at the wrong price."""
    slots = {datetime.fromisoformat(str(c["start"])) for c in ((s or {}).get("attributes") or {}).get("charges") or []}
    if not slots:
        return False
    t = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    t, last = datetime.fromtimestamp(t.timestamp(), tz=now.tzinfo), max(slots)
    while t < last:
        if t not in slots:
            return True
        t += timedelta(minutes=30)
    return False


def read(states: list[dict], now: datetime, tz: tzinfo) -> dict:
    """The meters as a display wants them. Times are Unix seconds; what isn't known is None."""
    s = find(states)
    w, kwh, gas = s.get("elec_w"), s.get("elec_kwh"), s.get("gas_kwh")
    return {
        "elec": {
            "w": _value(w),
            "w_at": _unix(w, "last_updated"),
            "kwh": _today(kwh, now, tz),
            "gbp": _today(s.get("elec_gbp"), now, tz),
            "at": _unix(kwh, "last_updated"),
            "est": _late(kwh, now, tz),
        },
        "gas": {
            "kwh": _today(gas, now, tz),
            "gbp": _today(s.get("gas_gbp"), now, tz),
            # Gas can go hours without being used, so hearing the same figure again counts.
            "at": _unix(gas, "last_reported", "last_updated"),
        },
    }


class MeterFeed:
    def __init__(self, ha: HomeAssistant, web: Dashboard, tz: tzinfo):
        self.ha, self.web, self.tz = ha, web, tz
        self._ids: list[str] = []
        self._reads = 0
        self._down = False

    def refresh(self, now: datetime) -> None:
        """Publish the latest figures. If Home Assistant can't be read the last ones stay, with their times."""
        if self._reads % LOOK_AGAIN == 0:
            self._ids = []  # a sensor may have appeared since
        try:
            states = [self.ha.state(eid) for eid in self._ids] if self._ids else self.ha.states()
            self._ids = [s["entity_id"] for s in find(states).values()]
            self.web.put("meter", read(states, now, self.tz))
            self._reads, self._down = self._reads + 1, False
        except Exception as e:  # noqa: BLE001 - only a display is waiting
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                self._ids = []  # renamed or replaced: look for them all again next time
            if not self._down:
                log.warning("Could not read the meters from Home Assistant: %s", type(e).__name__)
            self._down = True
