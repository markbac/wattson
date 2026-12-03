"""Publish results to Home Assistant through MQTT discovery."""

from __future__ import annotations

import json
import logging

import paho.mqtt.client as mqtt

from . import __version__
from .config import Settings
from .ledger import Day

log = logging.getLogger(__name__)

LABELS = {
    "always_on": "Always-on",
    "background": "Background",
    "cooking": "Cooking",
    "kettle": "Kettle",
    "late_night": "Late-night load",
    "unidentified": "Unidentified",
    "ev": "Car charging",
    "lighting": "Lighting",
}

# Insight sensors: key -> name and Home Assistant discovery settings.
# Averages in GBP have no device class: Home Assistant's "monetary" only allows running totals.
INSIGHTS = {
    "outdoor_temperature": (
        "Outdoor temperature",
        {"device_class": "temperature", "unit_of_measurement": "°C", "state_class": "measurement"},
    ),
    "heating_degree_days_today": (
        "Heating degree days today",
        {"unit_of_measurement": "°C·d", "state_class": "measurement", "icon": "mdi:thermometer-chevron-down"},
    ),
    "daylight_hours_today": (
        "Daylight today",
        {"device_class": "duration", "unit_of_measurement": "h", "icon": "mdi:weather-sunset"},
    ),
    "dark_energy_today": (
        "Energy used in darkness today",
        {"device_class": "energy", "unit_of_measurement": "kWh", "state_class": "total_increasing"},
    ),
    "lights_on": ("Lights on", {"state_class": "measurement", "icon": "mdi:lightbulb-group"}),
    "evening_lights_on": ("Evening lights on", {"device_class": "timestamp", "icon": "mdi:lightbulb-on"}),
    "weather_sensitivity": (
        "Extra energy per degree colder",
        {"unit_of_measurement": "kWh/°C", "state_class": "measurement", "icon": "mdi:home-thermometer"},
    ),
    "yesterday_vs_weather": (
        "Yesterday against the weather",
        {"unit_of_measurement": "%", "state_class": "measurement", "icon": "mdi:scale-balance"},
    ),
    "energy_today_vs_typical": (
        "Today against a typical day",
        {"unit_of_measurement": "%", "state_class": "measurement", "icon": "mdi:chart-bell-curve"},
    ),
    "average_daily_cost": (
        "Average daily cost (30 days)",
        {"unit_of_measurement": "GBP", "state_class": "measurement", "icon": "mdi:cash"},
    ),
    "always_on_annual_cost": (
        "Always-on cost per year",
        {"unit_of_measurement": "GBP", "state_class": "measurement", "icon": "mdi:cash"},
    ),
}


def label(category: str) -> str:
    return LABELS.get(category, category.replace("_", " ").title())


class Publisher:
    def __init__(self, s: Settings):
        self.s = s
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="wattson")
        if s.mqtt_user:
            self.client.username_pw_set(s.mqtt_user, s.mqtt_password)
        self.client.will_set(self._t("status"), "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect

    def _t(self, *parts: str) -> str:
        return "/".join((self.s.topic_prefix, *parts))

    def connect(self) -> None:
        self.client.connect(self.s.mqtt_host, self.s.mqtt_port)
        self.client.loop_start()

    @property
    def connected(self) -> bool:
        return self.client.is_connected()

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("MQTT login failed: %s", reason_code)
            return
        log.info("MQTT connected")
        # Announce on every connection: the broker marks us offline when a connection drops.
        self.client.publish(self._t("status"), "online", retain=True)
        self._discovery()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("MQTT disconnected: %s", reason_code)

    def close(self) -> None:
        self.client.publish(self._t("status"), "offline", retain=True)
        self.client.loop_stop()
        self.client.disconnect()

    def _device(self) -> dict:
        return {"identifiers": ["wattson"], "name": "Wattson", "manufacturer": "wattson", "sw_version": __version__}

    def _sensor(self, uid: str, name: str, state_topic: str, **extra) -> None:
        cfg = {
            "unique_id": f"wattson_{uid}",
            "object_id": f"wattson_{uid}",
            "name": name,
            "state_topic": state_topic,
            "availability_topic": self._t("status"),
            "device": self._device(),
            **extra,
        }
        self.client.publish(f"{self.s.discovery_prefix}/sensor/wattson/{uid}/config", json.dumps(cfg), retain=True)

    def _discovery(self) -> None:
        for cat in self.s.categories:
            name = label(cat)
            self._sensor(
                f"{cat}_power",
                f"{name} power",
                self._t(cat, "power"),
                device_class="power",
                unit_of_measurement="W",
                state_class="measurement",
            )
            self._sensor(
                f"{cat}_energy_today",
                f"{name} energy today",
                self._t(cat, "energy_today"),
                device_class="energy",
                unit_of_measurement="kWh",
                state_class="total_increasing",
            )
            self._sensor(
                f"{cat}_cost_today",
                f"{name} cost today",
                self._t(cat, "cost_today"),
                device_class="monetary",
                unit_of_measurement="GBP",
                state_class="total",
            )
        self._sensor(
            "always_on_level",
            "Always-on level",
            self._t("always_on_level"),
            device_class="power",
            unit_of_measurement="W",
            state_class="measurement",
        )
        self._sensor(
            "kettle_boils_today",
            "Kettle boils today",
            self._t("kettle_boils_today"),
            state_class="total_increasing",
            icon="mdi:kettle",
        )
        self._sensor(
            "ev_peak_energy_today",
            "Car charging at peak rate today",
            self._t("ev_peak_energy_today"),
            device_class="energy",
            unit_of_measurement="kWh",
            state_class="total_increasing",
        )
        self._sensor(
            "cost_today",
            "Electricity cost today",
            self._t("cost_today"),
            device_class="monetary",
            unit_of_measurement="GBP",
            state_class="total",
        )
        self._sensor(
            "data_lag",
            "Data lag",
            self._t("data_lag"),
            unit_of_measurement="min",
            state_class="measurement",
            icon="mdi:timer-sand",
            entity_category="diagnostic",
        )
        self._sensor(
            "events_today",
            "Events today",
            self._t("events", "state"),
            json_attributes_topic=self._t("events", "attributes"),
            icon="mdi:format-list-bulleted",
        )
        for key, (name, extra) in INSIGHTS.items():
            self._sensor(
                key,
                name,
                self._t("insights", key, "state"),
                json_attributes_topic=self._t("insights", key, "attributes"),
                **extra,
            )

    def publish(self, day: Day, power_now: dict[str, float], floor_w: float, lag_min: float, standing_p: float) -> None:
        pub = self.client.publish
        for cat in self.s.categories:
            pub(self._t(cat, "power"), round(power_now.get(cat, 0.0)), retain=True)
            pub(self._t(cat, "energy_today"), round(day.kwh.get(cat, 0.0), 3), retain=True)
            pub(self._t(cat, "cost_today"), round(day.pence.get(cat, 0.0) / 100, 2), retain=True)
        pub(self._t("always_on_level"), round(floor_w), retain=True)
        pub(self._t("kettle_boils_today"), len(day.kettle_starts), retain=True)
        pub(self._t("ev_peak_energy_today"), round(day.ev_peak_kwh, 3), retain=True)
        pub(self._t("cost_today"), round((sum(day.pence.values()) + standing_p) / 100, 2), retain=True)
        pub(self._t("data_lag"), round(lag_min, 1), retain=True)
        pub(self._t("events", "state"), len(day.events), retain=True)
        pub(self._t("events", "attributes"), json.dumps({"events": day.events[-20:]}), retain=True)

    def publish_insights(self, insights: dict[str, tuple[float | str | None, dict]]) -> None:
        for key, (state, attrs) in insights.items():
            if key not in INSIGHTS:
                continue
            self.client.publish(self._t("insights", key, "state"), "None" if state is None else state, retain=True)
            self.client.publish(self._t("insights", key, "attributes"), json.dumps(attrs), retain=True)
