import json
from types import SimpleNamespace

from wattson import heartbeat
from wattson.publish import Publisher


def publisher():
    s = SimpleNamespace(
        mqtt_user="u",
        mqtt_password="p",
        topic_prefix="wattson",
        discovery_prefix="homeassistant",
        categories=["kettle"],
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


def test_monetary_sensors_are_running_totals():
    # Home Assistant rejects device class "monetary" with any other state class.
    pub, sent = publisher()
    pub._discovery()
    configs = [json.loads(p) for t, p in sent if t.endswith("/config")]
    assert {c.get("state_class") for c in configs if c.get("device_class") == "monetary"} == {"total"}
