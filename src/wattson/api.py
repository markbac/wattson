"""Requests to the Octopus API, which is moving from api.octopus.energy to api.oegb-kraken.energy."""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)
NEW = "https://api.oegb-kraken.energy"
OLD = "https://api.octopus.energy"


def _unavailable(r: httpx.Response) -> bool:
    """The address itself is at fault. Refusals such as 401 or 429 would be the same on both."""
    return r.status_code in (404, 410) or r.status_code >= 500


def request(client: httpx.Client, method: str, path: str, **kwargs) -> httpx.Response:
    """Try the new address, then the old one. If neither works, report the new address's failure."""
    response: httpx.Response | None = None
    error: httpx.TransportError | None = None
    try:
        response = client.request(method, NEW + path, **kwargs)
        if not _unavailable(response):
            return response
        reason = f"HTTP {response.status_code}"
    except httpx.TransportError as e:
        error, reason = e, type(e).__name__
    log.warning("%s failed (%s); trying %s", NEW, reason, OLD)
    try:
        fallback = client.request(method, OLD + path, **kwargs)
        if not _unavailable(fallback):
            return fallback
    except httpx.TransportError as e:
        log.warning("%s failed (%s)", OLD, type(e).__name__)
    if response is None:
        raise error
    return response
