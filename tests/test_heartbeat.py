import httpx

from wattson import heartbeat


def test_status_thresholds():
    assert heartbeat.status(None, 30) == (False, "No meter readings")
    assert heartbeat.status(2.0, 30)[0] is True
    assert heartbeat.status(45.0, 30) == (False, "Meter data is 45 min old")


def test_beat_sends_kuma_style_params():
    seen = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    heartbeat.beat(client, "http://kuma/api/push/abc", True, "OK", 1.5)
    q = seen[0].url.params
    assert (q["status"], q["msg"], q["ping"]) == ("up", "OK", "90")


def test_beat_is_silent_without_url_and_on_errors():
    def boom(_):
        raise httpx.ConnectError("down")

    heartbeat.beat(httpx.Client(transport=httpx.MockTransport(boom)), None, True, "OK")
    heartbeat.beat(httpx.Client(transport=httpx.MockTransport(boom)), "http://kuma/x", True, "OK")
