"""Devices that measure their own power, and which category each one belongs to.

Home Assistant says what there is: plugs, sockets of a power strip, appliances. The choice of category is made on
the dashboard and kept in ``devices.json``. It adds to, and wins over, ``known_loads`` in the config file.
"""

from __future__ import annotations

import json
import re
import threading
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from statistics import quantiles

from .config import KnownLoad, watts_each
from .tariff import Rates

HOUR = timedelta(hours=1)
SUFFIX = re.compile(r" (power|current consumption)$", re.I)  # says what is measured, not what it is
MOST_TEXT = 40
MOST_CATEGORIES = 20
MOST_FEEDS = 30
MOST_ESTIMATES = 40
# A first guess at what makes up the always-on load, for a house with a lot of smart kit. Edited on the dashboard.
STARTING_ESTIMATES = [
    {"name": "Smart speakers, displays and clocks", "watts": 35},
    {"name": "Router and Wi-Fi points not on a measured plug", "watts": 25},
    {"name": "Smart plugs and strips on standby", "watts": 20},
    {"name": "Raspberry Pis and home server", "watts": 20},
    {"name": "Powerline adapters", "watts": 15},
    {"name": "Sonos speakers", "watts": 15},
    {"name": "Boiler, doorbell, car charger, meter display", "watts": 12},
    {"name": "Games console on standby", "watts": 10},
    {"name": "Smart bulbs and strips on standby", "watts": 8},
]
FEEDABLE = re.compile(r"^(light|switch)\.[a-z0-9_]{1,100}$")
MOST_SIGNALS = 30
# Entities that say whether something is on without measuring it: a TV, a games console, a computer on the network.
SIGNALABLE = re.compile(r"^(media_player|remote|device_tracker|binary_sensor)\.[a-z0-9_]{1,100}$")
SIGNAL_CLASSES = {"power", "running", "plug", "heat"}  # binary sensors that say a thing is running
KINDS = {"media_player": "TVs and speakers", "remote": "TVs and speakers", "device_tracker": "On the network"}
# Worked out by Wattson from what is left over, so nothing can be put in them.
WORKED_OUT = {"always_on", "background", "unidentified"}
SUGGESTED = {
    "computing": "Computers and network",
    "entertainment": "TV and entertainment",
    "refrigeration": "Fridges and freezers",
    "laundry": "Laundry",
    "lighting": "Lighting",
    "cooking": "Cooking",
    "kettle": "Kettle",
    "ev": "Car charging",
    "heating": "Heaters",
}
# Integrations whose power sensors are the whole house, or Wattson's own.
NOT_DEVICES = {"octopus_energy"}


class Refused(ValueError):
    """A change that can't be made, with a reason to show."""


def find(entities: list[dict], devices: list[dict], areas: list[dict], states: list[dict]) -> list[dict]:
    """Every power sensor of a real device, with the device it is part of."""
    by_id = {d["id"]: d for d in devices}
    area = {a["area_id"]: a["name"] for a in areas}
    state = {s["entity_id"]: s for s in states}
    out = []
    for e in entities:
        s = state.get(e["entity_id"])
        attrs = (s or {}).get("attributes") or {}
        unit = attrs.get("unit_of_measurement")
        ups = _ups(e, entities, state)
        if not s or not e["entity_id"].startswith("sensor.") or (attrs.get("device_class") != "power" and not ups):
            continue
        if (unit not in ("W", "kW") and not ups) or e.get("platform") in NOT_DEVICES or _ours(e) or _rating(e):
            continue
        d = by_id.get(e.get("device_id") or "") or {}
        parent = by_id.get(d.get("via_device_id") or "")
        # A socket can be a device of its own that hangs off the strip. A hub or bridge doesn't count as one.
        strip = parent if parent and _measures(parent["id"], entities, state) or _is_strip(parent) else None
        name = _name(d) or attrs.get("friendly_name") or e["entity_id"]
        if ups and name.lower() == "ups":
            name = "UPS"
        try:
            watts = float(s["state"]) * (watts_each(unit, ups and ups["full_w"]) or 0)
        except ValueError:
            watts = None
        out.append(
            {
                "entity": e["entity_id"],
                "device": d.get("id"),
                "parent": strip["id"] if strip else None,
                "group": _name(strip) if strip else name,
                "name": name,
                "label": "Everything plugged into it"
                if ups
                else SUFFIX.sub("", str(attrs.get("friendly_name") or name).strip()),
                "model": " ".join(x for x in (d.get("manufacturer"), d.get("model")) if x),
                "area": area.get(d.get("area_id") or (strip or {}).get("area_id") or ""),
                "unit": unit,
                "watts": None if watts is None else round(watts, 1),
                **({"full_w": ups["full_w"], "ups": {k: ups[k] for k in ("status", "runtime")}} if ups else {}),
            }
        )
    return sorted(out, key=lambda x: (x["group"].lower(), x["parent"] is not None, x["label"].lower()))


def switchables(entities: list[dict], devices: list[dict], areas: list[dict], states: list[dict]) -> list[dict]:
    """What a measured plug can feed: every light, and every switched socket of a power strip, with its room.
    Light strips list each segment as a light of its own, and groups list their members, so both are left out."""
    by_id = {d["id"]: d for d in devices}
    area = {a["area_id"]: a["name"] for a in areas}
    state = {s["entity_id"]: s for s in states}
    out = []
    for e in entities:
        eid, s = e["entity_id"], state.get(e["entity_id"])
        if not s or e.get("disabled_by") or "_segment_" in eid or "entity_id" in (s.get("attributes") or {}):
            continue
        d = by_id.get(e.get("device_id") or "") or {}
        if not (eid.startswith("light.") or (eid.startswith("switch.") and _is_socket(eid, d))):
            continue
        out.append(
            {
                "entity": eid,
                "name": str((s.get("attributes") or {}).get("friendly_name") or eid).strip(),
                "area": area.get(e.get("area_id") or d.get("area_id") or ""),
            }
        )
    return sorted(out, key=lambda x: ((x["area"] or "~").lower(), x["name"].lower()))


def signal_choices(entities: list[dict], devices: list[dict], areas: list[dict], states: list[dict]) -> list[dict]:
    """What can say when an unmeasured thing is on: media players, network trackers (a computer is on while it is
    connected), and binary sensors that say something is running. Phones tracked by their app are left out."""
    by_id = {d["id"]: d for d in devices}
    area = {a["area_id"]: a["name"] for a in areas}
    state = {s["entity_id"]: s for s in states}
    out = []
    for e in entities:
        eid, s = e["entity_id"], state.get(e["entity_id"])
        if not s or e.get("disabled_by") or not SIGNALABLE.match(eid) or e.get("platform") == "mobile_app":
            continue
        attrs = s.get("attributes") or {}
        domain = eid.split(".")[0]
        if "entity_id" in attrs or (domain == "binary_sensor" and attrs.get("device_class") not in SIGNAL_CLASSES):
            continue
        d = by_id.get(e.get("device_id") or "") or {}
        out.append(
            {
                "entity": eid,
                "name": str(attrs.get("friendly_name") or eid).strip(),
                "kind": KINDS.get(domain, "Says when it's running"),
                "area": area.get(e.get("area_id") or d.get("area_id") or ""),
                "state": s.get("state"),
            }
        )
    return sorted(out, key=lambda x: (x["kind"], x["name"].lower()))


def _is_socket(eid: str, d: dict) -> bool:
    """A switch that cuts the power to a socket, not a setting such as a strip's lights or child lock."""
    return _is_strip(d) and bool(re.search(r"_(switch|socket|outlet|plug|channel)_?\d*$", eid))


def _rating(e: dict) -> bool:
    """What a UPS is rated for, which is a number of watts but not anything using them."""
    return e.get("platform") == "nut" and ".nominal" in str(e.get("unique_id", ""))


def _ups(e: dict, entities: list[dict], state: dict) -> dict | None:
    """A UPS that reports its load only as a share of what it is rated for, with the rating to turn that into watts.
    One that reports real watts is found like any other device, so this one is left out."""
    if e.get("platform") != "nut" or not str(e.get("unique_id", "")).endswith("_ups.load") or not e.get("device_id"):
        return None
    if ((state.get(e["entity_id"]) or {}).get("attributes") or {}).get("unit_of_measurement") != "%":
        return None
    same = {
        str(x.get("unique_id", "")).rsplit("_", 1)[-1]: x["entity_id"]
        for x in entities
        if x.get("device_id") == e["device_id"] and x.get("platform") == "nut"
    }
    if "ups.realpower" in same:
        return None
    try:
        full = float((state.get(same.get("ups.realpower.nominal", "")) or {})["state"])
    except (KeyError, TypeError, ValueError):
        return None
    if full <= 0:
        return None
    return {"full_w": full, "status": same.get("ups.status"), "runtime": same.get("battery.runtime")}


def _name(d: dict | None) -> str:
    return str((d or {}).get("name_by_user") or (d or {}).get("name") or "").strip()


def _ours(e: dict) -> bool:
    return e.get("platform") == "mqtt" and str(e.get("unique_id", "")).startswith("wattson_")


def _measures(device: str, entities: list[dict], state: dict) -> bool:
    return any(
        e.get("device_id") == device
        and ((state.get(e["entity_id"]) or {}).get("attributes") or {}).get("device_class") == "power"
        for e in entities
    )


def _is_strip(d: dict | None) -> bool:
    return bool(d) and bool(re.search(r"strip|socket|plug|outlet|power|surge", f"{_name(d)} {d.get('model')}", re.I))


def usage(
    found: Iterable[dict],
    means: dict[str, dict[datetime, float]],
    prices: dict[datetime, float],
    rates: Rates,
    now: datetime,
) -> dict[str, dict]:
    """What each device used over the last 30 days, from Home Assistant's hourly averages."""
    out = {}
    for d in found:
        scale = (watts_each(d["unit"], d.get("full_w")) or 0) / 1000
        hours = {t: v * scale for t, v in means.get(d["entity"], {}).items() if t > now - timedelta(days=30)}
        if not hours:
            continue
        kwh = sum(hours.values())
        pence = sum(k * prices.get(t, rates.pence(t)) for t, k in hours.items())
        days = len(hours) / 24
        level = sorted(hours.values())
        out[d["entity"]] = {
            "days": round(days, 1),
            "kwh": round(kwh, 2),
            "gbp": round(pence / 100, 2),
            "gbp_per_year": round(pence / 100 * 365 / days) if days >= 1 else None,
            # What it draws even in its quietest hours.
            "idle_w": round(1000 * quantiles(level, n=10)[0]) if len(level) >= 24 else None,
        }
    return out


def typical(found: Iterable[dict], means: dict[str, dict[datetime, float]]) -> dict[str, dict]:
    """What each device draws on average whenever it reports, and when it last did. Needs a day of readings."""
    out = {}
    for d in found:
        hours, each = means.get(d["entity"]) or {}, watts_each(d["unit"], d.get("full_w"))
        if len(hours) >= 24 and each:
            seen = (max(hours) + HOUR).isoformat()
            out[d["entity"]] = {"watts": round(sum(hours.values()) / len(hours) * each, 1), "seen": seen}
    return out


def over_time(
    found: Iterable[dict],
    means: dict[str, dict[datetime, float]],
    prices: dict[datetime, float],
    rates: Rates,
    now: datetime,
    tz: tzinfo,
) -> dict[str, dict[str, list[list]]]:
    """What each device used as [when, kWh, pounds]: every finished day Home Assistant has averages for, and every
    hour of the last week. Days with fewer than 20 hours recorded are left out, as they would look like a drop."""
    out: dict[str, dict[str, list[list]]] = {"days": {}, "hours": {}}
    today, week = now.astimezone(tz).date().isoformat(), now - timedelta(days=7)
    for d in found:
        scale = (watts_each(d["unit"], d.get("full_w")) or 0) / 1000
        days: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0])
        hours = []
        for t, v in sorted(means.get(d["entity"], {}).items()):
            local, kwh = t.astimezone(tz), v * scale
            gbp = kwh * prices.get(t, rates.pence(t)) / 100
            x = days[local.date().isoformat()]
            x[0], x[1], x[2] = x[0] + kwh, x[1] + gbp, x[2] + 1
            if t >= week:
                hours.append([f"{local:%Y-%m-%dT%H}", round(kwh, 4), round(gbp, 4)])
        rows = [[day, round(k, 3), round(p, 3)] for day, (k, p, n) in sorted(days.items()) if n >= 20 and day < today]
        if rows:
            out["days"][d["entity"]] = rows
        if hours:
            out["hours"][d["entity"]] = hours
    return out


class DeviceStore:
    """Choices made on the dashboard. Used by the polling loop and the web server, so every access takes the lock."""

    def __init__(self, path: Path, base: list[KnownLoad], categories: list[str]):
        self.path = path
        self._base = {k.entity_id: k for k in base}
        self._built_in = [c for c in categories if c not in WORKED_OUT]
        self._lock = threading.Lock()
        self._chosen: dict[str, dict] = {}  # entity -> category (None to leave it out), name, unit
        self._labels: dict[str, str] = {}  # categories made here
        self._found: list[dict] = []
        self._usage: dict[str, dict] = {}
        self._trend: dict[str, dict[str, list[list]]] = {"days": {}, "hours": {}}
        self._typical: dict[str, dict] = {}  # entity -> its average watts, and when it last reported
        self._switchables: list[dict] = []
        self._estimates: list[dict] = [dict(x) for x in STARTING_ESTIMATES]
        self._signals: dict[str, dict] = {}  # entity -> name and category
        self._signal_choices: list[dict] = []
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self._chosen, self._labels = raw.get("devices") or {}, raw.get("categories") or {}
            if isinstance(raw.get("estimates"), list):
                self._estimates = raw["estimates"]
            if isinstance(raw.get("signals"), dict):
                self._signals = raw["signals"]

    def loads(self) -> list[KnownLoad]:
        """Every device with a category, for the breakdown."""
        with self._lock:
            found = {d["entity"]: d for d in self._found}
            out = [k for e, k in self._base.items() if e not in self._chosen]
            for e, c in self._chosen.items():
                if c["category"]:
                    # The rating as Home Assistant has it now, else as it was when chosen.
                    full = (found.get(e) or {}).get("full_w") or c.get("full_w")
                    out.append(KnownLoad(e, c["category"], c["unit"], full, (c.get("offline") or {}).get("watts")))
            return out

    def upses(self) -> list[dict]:
        """Each UPS: its name, and the entities that say whether it is on battery and for how long it can last."""
        with self._lock:
            return [
                {"name": (self._chosen.get(d["entity"]) or {}).get("name") or d["group"], **d["ups"]}
                for d in self._found
                if d.get("ups") and d["ups"].get("status")
            ]

    def labels(self) -> dict[str, str]:
        with self._lock:
            return dict(self._labels)

    def set_found(
        self,
        found: list[dict],
        used: dict[str, dict],
        trend: dict | None = None,
        lights: list[dict] | None = None,
        signals: list[dict] | None = None,
        usual: dict[str, dict] | None = None,
    ) -> None:
        with self._lock:
            self._typical = usual or {}
            # Kept in the file, because Home Assistant may have no readings left after a long time offline.
            newer = {
                e: self._typical[e]
                for e, c in self._chosen.items()
                if c.get("offline") and e in self._typical and c["offline"] != self._typical[e]
            }
            if newer:
                for e, x in newer.items():
                    self._chosen[e]["offline"] = dict(x)
                self._save()
            self._found, self._usage, self._trend = found, used, trend or {"days": {}, "hours": {}}
            if lights is not None:
                self._switchables = lights
            if signals is not None:
                self._signal_choices = signals

    def signals(self) -> dict[str, dict]:
        """Entities that say when something unmeasured is on, each with its name and category."""
        with self._lock:
            names = {x["entity"]: x["name"] for x in self._signal_choices}
            return {
                e: {**x, "name": x.get("name") or names.get(e) or e}
                for e, x in self._signals.items()
                if x.get("category")
            }

    def feeds(self) -> dict[str, dict]:
        """Each light or socket a measured device feeds: the device's entity, its category and its name.
        Only devices with a category count: one that isn't separated is not taken out of the meter."""
        with self._lock:
            out = {}
            names = {d["entity"]: d for d in self._found}
            called = {x["entity"]: x["name"] for x in self._switchables}
            for e, c in self._chosen.items():
                if not c.get("category"):
                    continue
                name = c.get("name") or (names.get(e) or {}).get("label") or e
                for light in c.get("feeds") or []:
                    out.setdefault(
                        light, {"plug": e, "category": c["category"], "plug_name": name, "name": called.get(light)}
                    )
            return out

    def rooms(self) -> dict[str, str]:
        """The room of each light and socket, as Home Assistant has it."""
        with self._lock:
            return {x["entity"]: x["area"] for x in self._switchables if x.get("area")}

    def entities(self) -> list[str]:
        with self._lock:
            return [d["entity"] for d in self._found]

    def view(self) -> dict:
        with self._lock:
            devices = []
            for d in self._found:
                chosen = self._chosen.get(d["entity"])
                base = self._base.get(d["entity"])
                devices.append(
                    {
                        **d,
                        "category": chosen["category"] if chosen else base.category if base else None,
                        "called": (chosen or {}).get("name") or "",
                        "from_config": chosen is None and base is not None,
                        "used": self._usage.get(d["entity"]),
                        "feeds": list((chosen or {}).get("feeds") or []),
                        "stays_on": bool((chosen or {}).get("offline")),
                        "usual": (chosen or {}).get("offline") or self._typical.get(d["entity"]),
                    }
                )
            return {
                "devices": devices,
                "switchables": list(self._switchables),
                "estimates": [dict(x) for x in self._estimates],
                "signals": [{"entity": e, **x} for e, x in self._signals.items()],
                "signal_choices": list(self._signal_choices),
                "categories": self._categories(),
                "labels": dict(self._labels),
                "trend": self._trend,
            }

    def _categories(self) -> list[dict]:
        keys = [*SUGGESTED, *self._built_in, *(k.category for k in self._base.values()), *self._labels]
        return [{"key": k, "label": self._labels.get(k) or SUGGESTED.get(k)} for k in dict.fromkeys(keys)]

    def assign(self, change: object) -> None:
        """Put a device in a category: ``category`` is a key, or ``new_category`` a name for a new one.
        Neither takes the device out of the breakdown."""
        if not isinstance(change, dict):
            raise Refused("That isn't a change Wattson understands.")
        if "estimates" in change and "entity" not in change:
            return self._set_estimates(change["estimates"])
        if "signal" in change and "entity" not in change:
            return self._set_signal(change)
        with self._lock:
            found = {d["entity"]: d for d in self._found}
            device = found.get(change.get("entity"))
            if device is None:
                raise Refused("Home Assistant no longer has that device.")
            category, labels = self._category(change)
            if category:
                self._check_overlap(device, found)
            before = self._chosen.get(device["entity"]) or {}
            feeds = self._feeds(change["feeds"], device["entity"]) if "feeds" in change else before.get("feeds") or []
            offline = (
                self._offline(change["stays_on"], device["entity"]) if "stays_on" in change else before.get("offline")
            )
            self._labels = labels
            self._chosen[device["entity"]] = {
                "category": category,
                "name": _text(change.get("name")),
                "unit": device["unit"],
                **({"full_w": device["full_w"]} if device.get("full_w") else {}),
                **({"feeds": feeds} if feeds else {}),
                **({"offline": offline} if offline else {}),
            }
            self._save()

    def _set_estimates(self, raw: object) -> None:
        """Things nothing measures, as you think they are: a name, watts while on, hours a day it is on (24 for
        always on), its room, a category, and the measured plug it is on, if any. One on a measured plug is already
        in that plug's reading, so it only says what makes the reading up and is never counted again."""
        if not isinstance(raw, list) or len(raw) > MOST_ESTIMATES:
            raise Refused(f"Up to {MOST_ESTIMATES} estimates.")
        with self._lock:
            plugs = {d["entity"] for d in self._found} | set(self._chosen)
            cats = {c["key"] for c in self._categories()}
        out = []
        for x in raw:
            if not isinstance(x, dict):
                raise Refused("That isn't a change Wattson understands.")
            name, watts, hours = _text(x.get("name")), x.get("watts"), x.get("hours", 24)
            if not name:
                raise Refused("Each estimate needs a name.")
            if isinstance(watts, bool) or not isinstance(watts, int | float) or not 0 <= watts <= 5000:
                raise Refused("Watts have to be a number from 0 to 5000.")
            if isinstance(hours, bool) or not isinstance(hours, int | float) or not 0 <= hours <= 24:
                raise Refused("Hours a day have to be a number from 0 to 24.")
            on, category = x.get("on") or None, x.get("category") or None
            if on is not None and (not isinstance(on, str) or on not in plugs):
                raise Refused("Home Assistant no longer has that plug.")
            if category is not None and (not isinstance(category, str) or category not in cats):
                raise Refused("That category doesn't exist.")
            item = {"name": name, "watts": round(float(watts), 1), "hours": round(float(hours), 1)}
            if room := _text(x.get("room")):
                item["room"] = room
            if category:
                item["category"] = category
            if on:
                item["on"] = on
            out.append(item)
        with self._lock:
            self._estimates = out
            self._save()

    def _set_signal(self, change: dict) -> None:
        """Link an entity that says when something is on to a category, or unlink it with no category."""
        eid = change["signal"]
        with self._lock:
            known = {x["entity"] for x in self._signal_choices}
            if not isinstance(eid, str) or not SIGNALABLE.match(eid) or (eid not in known and eid not in self._signals):
                raise Refused("Home Assistant doesn't have that.")
            category, labels = self._category(change)
            if not category:
                self._signals.pop(eid, None)
            else:
                if eid not in self._signals and len(self._signals) >= MOST_SIGNALS:
                    raise Refused(f"Up to {MOST_SIGNALS} can be linked.")
                self._signals[eid] = {"name": _text(change.get("name")), "category": category}
            self._labels = labels
            self._save()

    def _offline(self, raw: object, entity: str) -> dict | None:
        """For a device that stays on when its sensor drops off, such as a fridge: what to take as its power then."""
        if not isinstance(raw, bool):
            raise Refused("That isn't a change Wattson understands.")
        if not raw:
            return None
        known = (self._chosen.get(entity) or {}).get("offline") or self._typical.get(entity)
        if not known:
            raise Refused("Wattson needs a day of its readings first, to know what it usually draws.")
        return dict(known)

    def _feeds(self, raw: object, plug: str) -> list[str]:
        """Lights and sockets a device feeds. Each can be fed by one device only, as it is measured there."""
        if not isinstance(raw, list) or len(raw) > MOST_FEEDS or not all(isinstance(x, str) for x in raw):
            raise Refused(f"Choose up to {MOST_FEEDS} lights or sockets.")
        known = {x["entity"] for x in self._switchables}
        out = list(dict.fromkeys(raw))
        if any(not FEEDABLE.match(x) or (known and x not in known) for x in out):
            raise Refused("Home Assistant doesn't have one of those lights or sockets.")
        for other, c in self._chosen.items():
            taken = set(c.get("feeds") or []) & set(out)
            if other != plug and taken:
                raise Refused("One of those is already on another plug. Take it off there first.")
        return out

    def _category(self, change: dict) -> tuple[str | None, dict[str, str]]:
        labels = dict(self._labels)
        if new := _text(change.get("new_category")):
            for c in self._categories():
                if (c["label"] or c["key"].replace("_", " ")).lower() == new.lower():
                    return c["key"], labels
            key = re.sub(r"[^a-z0-9]+", "_", new.lower()).strip("_")
            if not key:
                raise Refused("Give the category a name with letters or numbers in it.")
            if key in WORKED_OUT:
                raise Refused("Wattson works that one out itself. Please choose another name.")
            if len(labels) >= MOST_CATEGORIES:
                raise Refused(f"There can be {MOST_CATEGORIES} categories of your own at most.")
            labels[key] = new
            return key, labels
        key = change.get("category")
        if key is None or key == "":
            return None, labels
        if not isinstance(key, str) or key not in {c["key"] for c in self._categories()}:
            raise Refused("That category doesn't exist.")
        if key not in labels and key not in self._built_in and key in SUGGESTED:
            labels[key] = SUGGESTED[key]
        return key, labels

    def _check_overlap(self, device: dict, found: dict[str, dict]) -> None:
        """A strip's total already holds its sockets, so counting both would count them twice."""
        for d in found.values():
            chosen, base = self._chosen.get(d["entity"]), self._base.get(d["entity"])
            if not (chosen["category"] if chosen else base):
                continue
            if d["parent"] and d["parent"] == device["device"]:
                raise Refused(
                    "Some of its sockets already have a category. Use the sockets or the whole strip, not both."
                )
            if device["parent"] and device["parent"] == d["device"]:
                raise Refused("The whole strip already has a category. Take that off first to use its sockets.")

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        doc = {
            "devices": self._chosen,
            "categories": self._labels,
            "estimates": self._estimates,
            "signals": self._signals,
        }
        tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def _text(x: object) -> str:
    """Short plain text from outside."""
    if x is None:
        return ""
    if not isinstance(x, str):
        raise Refused("Names have to be text.")
    return " ".join("".join(c for c in x if c.isprintable()).split())[:MOST_TEXT]
