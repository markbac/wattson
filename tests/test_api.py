from datetime import UTC, datetime

import httpx
import pytest

from wattson import api
from wattson.octopus import Octopus, OctopusError
from wattson.tariff import fetch_rates

NEW, OLD = httpx.URL(api.NEW).host, httpx.URL(api.OLD).host


def client(seen, new, old=None):
    def handle(r):
        seen.append(r.url.host)
        result = new if r.url.host == NEW else old
        if isinstance(result, Exception):
            raise result
        return result

    return httpx.Client(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize("status", [200, 400, 401, 429])
def test_new_address_answers(status):
    seen = []
    assert api.request(client(seen, httpx.Response(status)), "GET", "/v1/x").status_code == status
    assert seen == [NEW]


@pytest.mark.parametrize("failure", [httpx.Response(410), httpx.Response(503), httpx.ConnectError("dns")])
def test_falls_back_to_old_address(failure):
    seen = []
    assert api.request(client(seen, failure, httpx.Response(200)), "GET", "/v1/x").status_code == 200
    assert seen == [NEW, OLD]


@pytest.mark.parametrize("old", [httpx.Response(410), httpx.ConnectError("gone")])
def test_both_failing_reports_the_new_address(old):
    r = api.request(client([], httpx.Response(503), old), "GET", "/v1/x")
    assert (r.status_code, r.url.host) == (503, NEW)
    with pytest.raises(httpx.ConnectError, match="dns"):
        api.request(client([], httpx.ConnectError("dns"), old), "GET", "/v1/x")


def test_rate_limit_is_not_retried_on_the_old_address():
    seen = []
    refused = httpx.Response(200, json={"errors": [{"message": "Too many requests."}]})
    with pytest.raises(OctopusError, match="Too many"):
        Octopus("key", "A-1", client(seen, refused)).discover()
    assert seen == [NEW]


def test_later_rate_pages_can_fall_back():
    seen = []

    def handle(r):
        seen.append((r.url.host, r.url.params.get("page")))
        if r.url.host == NEW:
            return httpx.Response(410)
        row = {"valid_from": "2026-12-01T00:00:00Z", "valid_to": None, "value_inc_vat": 6.6}
        more = None if r.url.params.get("page") else f"{api.OLD}{r.url.path}?page=2"
        return httpx.Response(200, json={"results": [row], "next": more})

    c = httpx.Client(transport=httpx.MockTransport(handle))
    assert len(fetch_rates(c, "E-1R-X-G", datetime(2026, 12, 1, tzinfo=UTC))) == 2
    assert seen == [(NEW, None), (OLD, None), (NEW, "2"), (OLD, "2")]
