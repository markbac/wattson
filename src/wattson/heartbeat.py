"""Optional heartbeat to a push monitor such as Uptime Kuma, so a stopped or stuck service raises an alert."""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


def status(lag_minutes: float | None, max_lag: float, mqtt_connected: bool = True) -> tuple[bool, str]:
    """Whether the service is healthy, and a short message for the monitor."""
    if not mqtt_connected:
        return False, "Not connected to MQTT"
    if lag_minutes is None:
        return False, "No meter readings"
    if lag_minutes > max_lag:
        return False, f"Meter data is {lag_minutes:.0f} min old"
    return True, f"OK, data {lag_minutes:.1f} min old"


def beat(client: httpx.Client, url: str | None, ok: bool, message: str, lag_minutes: float | None = None) -> None:
    if not url:
        return
    params = {"status": "up" if ok else "down", "msg": message}
    if lag_minutes is not None:
        params["ping"] = str(round(lag_minutes * 60))
    try:
        client.get(url, params=params, timeout=10).raise_for_status()
    except httpx.HTTPError as e:
        # Never let monitoring break the service; the monitor will notice the missing beat.
        log.warning("Heartbeat failed: %s", type(e).__name__)
