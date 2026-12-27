"""Configuration: secrets come from environment variables, everything else from a YAML file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from fnmatch import fnmatch
from pathlib import Path

import yaml

# Categories every install has. Known loads (plugs, chargers) can add more.
BASE_CATEGORIES = ["always_on", "background", "cooking", "kettle", "late_night", "heating", "unidentified", "ev"]


@dataclass(slots=True)
class KnownLoad:
    """A Home Assistant power sensor whose watts are assigned straight to a category."""

    entity_id: str
    category: str
    unit: str = "W"  # "W", "kW", or "%" of ``full_w`` for a UPS that reports only its load
    full_w: float | None = None
    offline_w: float | None = None  # taken as its power while its sensor is offline; None = counts as nothing


def watts_each(unit: str, full_w: float | None = None) -> float | None:
    """How many watts one of ``unit`` is, or None if it can't be turned into watts."""
    u = unit.lower()
    if u == "%":
        return full_w / 100 if full_w else None
    return {"w": 1.0, "kw": 1000.0}.get(u)


@dataclass(slots=True)
class SwitchedLoad:
    """Home Assistant entities (matched by a pattern such as ``light.*``) whose on/off state is followed.
    Their wattage is learned from the meter unless ``watts`` fixes it."""

    match: str
    category: str = "lighting"
    watts: float | None = None
    assumed_watts: float = 9.0  # for the dashboard's estimates, until the real figure is learned
    # Light strips list each segment as a light of its own, on top of the whole strip.
    exclude: list[str] = field(default_factory=lambda: ["*_segment_*"])

    def matches(self, entity_id: str) -> bool:
        return fnmatch(entity_id, self.match) and not any(fnmatch(entity_id, x) for x in self.exclude)


@dataclass(slots=True)
class ScheduledLoad:
    """A load on a timer, such as electric underfloor heating: the same wattage switched on and off at the same
    times every day. Too small or too long for the event rules, so it is looked for at its own times."""

    name: str
    watts: float
    times: list[str]  # local "HH:MM-HH:MM" spans; one may run past midnight
    category: str = "heating"
    slack_min: float = 5  # how far from the set time a switching is still taken as this load's; timers keep good time

    def __post_init__(self) -> None:
        if self.watts <= 0 or not self.times:
            raise SystemExit(f"scheduled load {self.name!r} needs watts and times")
        self.spans()  # raises on a badly written time

    def spans(self) -> list[tuple[time, time]]:
        out = []
        for span in self.times:
            try:
                a, b = (time.fromisoformat(x.strip()) for x in str(span).split("-"))
            except ValueError:
                raise SystemExit(f'scheduled load {self.name!r}: times are written like "05:50-07:50"') from None
            out.append((a, b))
        return out


@dataclass(slots=True)
class Rules:
    """Thresholds for classifying switch-on events. Defaults fit a typical UK kitchen."""

    min_step_w: float = 600
    ev_min_w: float = 5500
    kettle_min_w: float = 2250
    kettle_max_w: float = 3400
    kettle_min_s: float = 20  # one cup takes well under a minute
    kettle_max_s: float = 300
    late_night_min_w: float = 2100
    late_night_min_s: float = 480
    late_night_hours: tuple[int, int] = (22, 1)  # local hours, wraps midnight
    cooking_min_w: float = 900
    cooking_max_s: float = 1200  # for a load on its own; longer ones are more likely to be a dishwasher
    cooking_gap_s: float = 240  # bursts closer together than this are one cooking session
    cooking_burst_max_s: float = 5400  # longest single burst within a session
    cooking_hours: tuple[int, int] = (6, 23)
    scheduled: list[ScheduledLoad] = field(default_factory=list)  # from scheduled_loads


@dataclass(slots=True)
class Tariff:
    """Fallback time-of-day tariff, used when the Octopus rates API returns nothing."""

    peak_p: float = 35.85
    offpeak_p: float = 6.6
    offpeak_start: str = "23:30"
    offpeak_end: str = "05:30"
    standing_p_per_day: float = 44.85


@dataclass(slots=True)
class Appliance:
    """An appliance that reports its own energy, and perhaps its water and whether it is running."""

    energy: str  # kWh, always rising
    water: str | None = None  # litres, always rising
    state: str | None = None  # "run" while it is running
    category: str = "laundry"  # where the meter's big heating step early in a run is counted


@dataclass(slots=True)
class House:
    """Home Assistant entities behind the household insights. All optional: each insight needs its own."""

    outdoor_temperature: str | None = None
    forecast: str | None = None  # a weather entity with a daily forecast
    rooms: dict[str, str] = field(default_factory=dict)  # room name -> indoor temperature sensor
    carbon_intensity: str | None = None  # gCO2/kWh of the grid
    appliances: dict[str, Appliance] = field(default_factory=dict)  # a name may also give just the energy sensor
    weather_service: str | None = None  # "open-meteo": sees the house's position to about 10 km
    car_sessions: str | None = None  # address of an app that records which car was on the charger
    dispatching: str = "binary_sensor.octopus_energy_*_intelligent_dispatching"
    bill_day: int = 1  # day of the month a bill starts, 1 to 28
    boiler_efficiency: float = 0.85

    def __post_init__(self) -> None:
        if not 1 <= self.bill_day <= 28:
            raise SystemExit("house.bill_day must be between 1 and 28")
        if self.weather_service not in (None, "open-meteo"):
            raise SystemExit('house.weather_service can only be "open-meteo"')
        if self.car_sessions and not self.car_sessions.startswith(("http://", "https://")):
            raise SystemExit("house.car_sessions must start with http:// or https://")
        self.appliances = {
            n: a if isinstance(a, Appliance) else Appliance(a) if isinstance(a, str) else Appliance(**a)
            for n, a in self.appliances.items()
        }


@dataclass(slots=True)
class AlertConfig:
    """Messages to a phone through Home Assistant. Off unless ``notify`` names where to send them."""

    notify: str | None = None  # such as notify.mobile_app_my_phone
    quiet: list[str] = field(default_factory=lambda: ["22:00", "07:30"])  # nothing is sent between these
    # Kinds not wanted: cheap, base_load, cold, weekly, price, backup, power
    off: list[str] = field(default_factory=list)
    link: str | None = None  # opened by tapping a message

    def __post_init__(self) -> None:
        self.notify = (self.notify or "").removeprefix("notify.") or None
        try:
            [time.fromisoformat(x) for x in self.quiet]
            ok = len(self.quiet) == 2
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise SystemExit('alerts.quiet must be two times in quotes, such as ["22:00", "07:30"]')


@dataclass(slots=True)
class DashboardConfig:
    """The web dashboard. Off unless it has a port. It has no login: keep it on your home network."""

    port: int | None = None
    host: str = "0.0.0.0"  # noqa: S104 - it is there to be opened from other devices
    editable: bool = True  # lets the page set device categories; nothing else can be changed there
    names: list[str] = field(default_factory=list)  # addresses it is opened by, besides an IP or a .local name


@dataclass(slots=True)
class Settings:
    octopus_api_key: str
    octopus_account: str
    ha_url: str
    ha_token: str
    mqtt_host: str
    mqtt_port: int = 1883
    mqtt_user: str | None = None
    mqtt_password: str | None = None
    timezone: str = "Europe/London"
    poll_minutes: int = 5
    settle_minutes: int = 10  # only finalise samples this old, so context exists on both sides
    always_on_w: float | None = None  # None = learn it from the data
    known_loads: list[KnownLoad] = field(default_factory=list)
    rules: Rules = field(default_factory=Rules)
    tariff: Tariff = field(default_factory=Tariff)
    state_dir: Path = Path("/data")
    topic_prefix: str = "wattson"
    discovery_prefix: str = "homeassistant"
    heartbeat_url: str | None = None  # e.g. an Uptime Kuma push URL; contains a token, so set it in .env
    max_lag_minutes: float = 30
    switched_loads: list[SwitchedLoad] = field(default_factory=lambda: [SwitchedLoad("light.*")])
    tempest_token: str | None = None
    tempest_local: bool = False  # listen for Tempest broadcasts on the local network instead of the API
    tempest_stations: list[int] = field(default_factory=list)  # empty = every station on the account
    latitude: float | None = None  # None = from the Tempest station, else from Home Assistant
    longitude: float | None = None
    heating_base_c: float = 15.5  # outdoor temperature above which the house needs no heating
    house: House = field(default_factory=House)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    category_labels: dict[str, str] = field(default_factory=dict)  # of categories made on the dashboard

    @property
    def categories(self) -> list[str]:
        extra = [k.category for k in self.known_loads] + [k.category for k in self.switched_loads]
        extra += [k.category for k in self.rules.scheduled]
        return BASE_CATEGORIES + sorted(set(extra) - set(BASE_CATEGORIES))


def _env(name: str, default: str | None = None, required: bool = True) -> str | None:
    value = os.environ.get(name, default)
    if required and not value:
        raise SystemExit(f"Missing required environment variable {name}. See .env.example.")
    return value


def load(path: str | os.PathLike[str] | None = None) -> Settings:
    path = Path(path or os.environ.get("WATTSON_CONFIG", "config.yaml"))
    raw: dict = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    rules = Rules(**{k: tuple(v) if isinstance(v, list) else v for k, v in (raw.get("rules") or {}).items()})
    rules.scheduled = [ScheduledLoad(**k) for k in raw.get("scheduled_loads") or []]
    tariff = Tariff(**(raw.get("tariff") or {}))
    known = [KnownLoad(**k) for k in (raw.get("known_loads") or [])]
    switched = (
        [SwitchedLoad(**k) for k in raw["switched_loads"] or []]
        if "switched_loads" in raw
        else [SwitchedLoad("light.*")]
    )
    location = raw.get("location") or {}

    return Settings(
        octopus_api_key=_env("OCTOPUS_API_KEY"),
        octopus_account=_env("OCTOPUS_ACCOUNT"),
        ha_url=_env("HA_URL").rstrip("/"),
        ha_token=_env("HA_TOKEN"),
        mqtt_host=_env("MQTT_HOST"),
        mqtt_port=int(_env("MQTT_PORT", "1883")),
        mqtt_user=_env("MQTT_USER", required=False),
        mqtt_password=_env("MQTT_PASSWORD", required=False),
        timezone=raw.get("timezone", "Europe/London"),
        poll_minutes=int(raw.get("poll_minutes", 5)),
        settle_minutes=int(raw.get("settle_minutes", 10)),
        always_on_w=raw.get("always_on_w"),
        known_loads=known,
        rules=rules,
        tariff=tariff,
        state_dir=Path(os.environ.get("WATTSON_STATE_DIR", "/data")),
        topic_prefix=raw.get("topic_prefix", "wattson"),
        discovery_prefix=raw.get("discovery_prefix", "homeassistant"),
        heartbeat_url=_env("WATTSON_HEARTBEAT_URL", required=False) or None,
        max_lag_minutes=float(raw.get("max_lag_minutes", 30)),
        switched_loads=switched,
        tempest_token=_env("TEMPEST_TOKEN", required=False) or None,
        tempest_local=bool(raw.get("tempest_local", False)),
        tempest_stations=[int(x) for x in raw.get("tempest_stations") or []],
        latitude=location.get("latitude"),
        longitude=location.get("longitude"),
        heating_base_c=float(raw.get("heating_base_c", 15.5)),
        house=House(**(raw.get("house") or {})),
        dashboard=DashboardConfig(**(raw.get("dashboard") or {})),
        alerts=AlertConfig(**(raw.get("alerts") or {})),
    )
