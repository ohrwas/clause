"""Http client retry/backoff behaviour, driven through httpx.MockTransport (no real network)."""

from __future__ import annotations

import httpx
import pytest

from clause.http import Http


def make(handler, sleeps=None, monkeypatch=None):
    h = Http()
    h.client = httpx.Client(transport=httpx.MockTransport(handler), headers=h.client.headers)
    return h


@pytest.fixture
def sleeps(monkeypatch):
    rec: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: rec.append(s))
    return rec


def sequence(*responses):
    """Handler that plays responses in order; an Exception instance is raised instead."""
    it = iter(responses)
    calls = []

    def handler(request):
        calls.append(request)
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r

    handler.calls = calls
    return handler


def test_success_returns_json():
    h = make(sequence(httpx.Response(200, json={"ok": 1})))
    assert h.get_json("https://x.test/a", params={"q": "1"}) == {"ok": 1}


def test_params_are_sent():
    seen = {}

    def handler(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, json={})

    make(handler).get_json("https://x.test/a", params={"limit": 5, "cursor": "abc"})
    assert seen == {"limit": "5", "cursor": "abc"}


def test_429_then_success_retries(sleeps):
    h = make(sequence(httpx.Response(429), httpx.Response(200, json={"ok": True})))
    assert h.get_json("https://x.test/a") == {"ok": True}
    assert len(sleeps) == 1


def test_429_honours_retry_after_header(sleeps):
    h = make(sequence(httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(200, json={})))
    h.get_json("https://x.test/a")
    assert sleeps == [3.0]


def test_retry_after_is_capped(sleeps):
    h = make(sequence(httpx.Response(429, headers={"retry-after": "9999"}), httpx.Response(200, json={})))
    h.get_json("https://x.test/a")
    assert sleeps[0] <= 30


def test_retry_after_garbage_falls_back_to_backoff(sleeps):
    h = make(sequence(httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}), httpx.Response(200, json={})))
    h.get_json("https://x.test/a")
    assert len(sleeps) == 1 and sleeps[0] > 0


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_transient_5xx_then_success(sleeps, code):
    h = make(sequence(httpx.Response(code), httpx.Response(code), httpx.Response(200, json={"v": code})))
    assert h.get_json("https://x.test/a") == {"v": code}
    assert len(sleeps) == 2


def test_backoff_grows(sleeps):
    h = make(sequence(*[httpx.Response(503)] * 3, httpx.Response(200, json={})))
    h.get_json("https://x.test/a")
    assert sleeps == sorted(sleeps) and sleeps[-1] > sleeps[0]


def test_5xx_exhausted_raises_status_error(sleeps):
    handler = sequence(*[httpx.Response(503)] * 10)
    h = make(handler)
    with pytest.raises(httpx.HTTPStatusError) as e:
        h.get_json("https://x.test/a", retries=2)
    assert e.value.response.status_code == 503
    assert len(handler.calls) == 3  # initial try + 2 retries


def test_429_exhausted_raises(sleeps):
    h = make(sequence(*[httpx.Response(429)] * 10))
    with pytest.raises(httpx.HTTPStatusError):
        h.get_json("https://x.test/a", retries=1)


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_4xx_is_not_retried(sleeps, code):
    handler = sequence(httpx.Response(code), httpx.Response(200, json={}))
    with pytest.raises(httpx.HTTPStatusError):
        make(handler).get_json("https://x.test/a")
    assert len(handler.calls) == 1 and sleeps == []


def test_timeout_then_success_retries(sleeps):
    h = make(sequence(httpx.ReadTimeout("t"), httpx.Response(200, json={"a": 1})))
    assert h.get_json("https://x.test/a") == {"a": 1}
    assert len(sleeps) == 1


def test_timeout_exhausted_raises_transport_error(sleeps):
    handler = sequence(*[httpx.ConnectTimeout("t")] * 10)
    with pytest.raises(httpx.TransportError):
        make(handler).get_json("https://x.test/a", retries=2)
    assert len(handler.calls) == 3


def test_connect_error_retried(sleeps):
    h = make(sequence(httpx.ConnectError("x"), httpx.Response(200, json=[1])))
    assert h.get_json("https://x.test/a") == [1]


def test_retries_zero_means_single_attempt(sleeps):
    handler = sequence(httpx.Response(503), httpx.Response(200, json={}))
    with pytest.raises(httpx.HTTPStatusError):
        make(handler).get_json("https://x.test/a", retries=0)
    assert len(handler.calls) == 1


def test_invalid_json_body_raises_value_error_not_traceback_type(sleeps):
    h = make(sequence(httpx.Response(200, content=b"<html>gateway</html>")))
    with pytest.raises(ValueError):  # json.JSONDecodeError is a ValueError
        h.get_json("https://x.test/a")


def test_sends_user_agent():
    seen = {}

    def handler(req):
        seen["ua"] = req.headers.get("user-agent")
        return httpx.Response(200, json={})

    make(handler).get_json("https://x.test/a")
    assert seen["ua"].startswith("clause-cli/")


def test_rules_command_http_429_then_success_end_to_end(cli, monkeypatch, sleeps):
    """The CLI survives a 429 from a venue because the Http layer retries (transport-level mock)."""
    from conftest import KALSHI, kalshi_event, kalshi_market

    state = {"n": 0}

    def handler(req):
        path = req.url.path
        if path.endswith("/markets/KX-1"):
            state["n"] += 1
            if state["n"] == 1:
                return httpx.Response(429, headers={"retry-after": "1"})
            return httpx.Response(200, json={"market": kalshi_market("KX-1")})
        if "/events/" in path:
            ev = kalshi_event()
            ev.pop("markets")
            return httpx.Response(200, json={"event": ev})
        return httpx.Response(404)

    real_init = Http.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.client = httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(Http, "__init__", init)
    d = cli("rules", "kalshi:KX-1", "--json", expect=0).json()
    assert d["ref"] == "kalshi:KX-1" and state["n"] == 2 and sleeps == [1.0]


def test_cli_5xx_exhausted_is_clean_error(cli, monkeypatch, sleeps):
    handler = lambda req: httpx.Response(503)  # noqa: E731
    real_init = Http.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.client = httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(Http, "__init__", init)
    r = cli("rules", "kalshi:KX-1", "--json")
    assert r.exit_code == 1 and "503" in r.json()["error"]
    assert len(sleeps) == 4  # default 4 retries
