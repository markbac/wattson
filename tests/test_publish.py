import json
from types import SimpleNamespace

from wattson import heartbeat
from wattson.config import House
from wattson.ledger import Day
from wattson.publish import Publisher


def publisher():
    s = SimpleNamespace(
        mqtt_user="u",
        mqtt_password="p",
        topic_prefix="wattson",
        discovery_prefix="homeassistant",
        categories=["kettle"],
        timezone="Europe/London",
        house=House(appliances={"Washing machine": "sensor.w"}),
    )
    pub = Publisher(s)
    sent = []
    pub.client.publish = lambda topic, payload, retain=False: sent.append((topic, payload))
    return pub, sent


def test_rejected_login_is_logged_and_publishes_nothing(caplog):
    pub, sent = publisher()
    pub._on_connect(None, None, None, SimpleNamespace(is_failure=True), None)
    assert sent == []
    assert "MQTT login failed" in caplog.text


def test_every_connection_announces_status_and_sensors():
    pub, sent = publisher()
    for _ in range(2):
        sent.clear()
        pub._on_connect(None, None, None, SimpleNamespace(is_failure=False), None)
        assert sent[0] == ("wattson/status", "online")
        assert any(t == "homeassistant/sensor/wattson/kettle_power/config" for t, _ in sent)


def test_heartbeat_is_down_without_mqtt():
    assert heartbeat.status(0.1, 30, False) == (False, "Not connected to MQTT")


def test_daily_costs_say_when_they_restarted():
    pub, sent = publisher()
    pub.publish(Day("2026-07-01", pence={"kettle": 150.0}), {}, 300, 5, 50.0)
    assert json.loads(dict(sent)["wattson/cost_today"]) == {"value": 2.0, "last_reset": "2026-07-01T00:00:00+01:00"}


def test_insights_include_configured_appliances_and_the_alert():
    pub, sent = publisher()
    pub._discovery()
    topics = {t for t, _ in sent}
    assert "homeassistant/sensor/wattson/last_use_washing_machine/config" in topics
    assert "homeassistant/binary_sensor/wattson/base_load_rising/config" in topics


def test_monetary_sensors_are_running_totals():
    # Home Assistant rejects device class "monetary" with any other state class.
    pub, sent = publisher()
    pub._discovery()
    configs = [json.loads(p) for t, p in sent if t.endswith("/config")]
    assert {c.get("state_class") for c in configs if c.get("device_class") == "monetary"} == {"total"}
