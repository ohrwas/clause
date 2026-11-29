"""Shared test harness: offline fake venues, temp DB, CLI runner. No real network is ever used."""

from __future__ import annotations

import copy
import json

import httpx
import pytest
from typer.testing import CliRunner

from clause import http as http_mod
from clause.cli import app
from clause.http import Http

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"

GATEWAY = "https://gateway.polymarket.us"

KALSHI_RULES = (
    "If the price of Bitcoin is above $100,000 at 5:00 PM EST on December 31, 2026, "
    "then the market resolves to Yes. The outcome is verified using CF Benchmarks BRTI."
)
POLY_RULES = (
    "This market resolves to Yes if the price of Bitcoin is above $100,000 at 5:00 PM EST on "
    "December 31, 2026. The resolution source is CF Benchmarks BRTI."
)
RISKY_RULES = (
    "Resolves Yes if the company announces a purchase by June 30, 2026. "
    "Resolution is at the sole discretion of the exchange based on credible reporting."
)


def kalshi_market(ticker="KXBTC-26DEC31-T100000", rules=KALSHI_RULES, **kw):
    m = {
        "ticker": ticker, "event_ticker": "KXBTC-26DEC31", "title": "Will Bitcoin be above $100,000 on December 31, 2026?",
        "yes_sub_title": "Above $100,000", "rules_primary": rules, "rules_secondary": "",
        "close_time": "2026-12-31T22:00:00Z", "status": "active", "yes_bid_dollars": "0.4000",
        "yes_ask_dollars": "0.4400", "last_price_dollars": "0.4200", "volume_fp": "125000", "early_close_condition": "",
    }
    m.update(kw)
    return m


def kalshi_event(markets=None, event_ticker="KXBTC-26DEC31", title="Bitcoin price on Dec 31, 2026"):
    return {
        "event_ticker": event_ticker, "series_ticker": "KXBTC", "title": title, "sub_title": "",
        "category": "Crypto", "settlement_sources": [{"name": "CF Benchmarks", "url": "https://cfbenchmarks.com"}],
        "markets": markets if markets is not None else [kalshi_market()],
    }


def poly_market(slug="bitcoin-above-100k-dec-31-2026", rules=POLY_RULES, **kw):
    m = {
        "slug": slug, "question": "Will Bitcoin be above $100,000 on December 31, 2026?", "description": rules,
        "resolutionSource": "https://www.cfbenchmarks.com", "endDate": "2026-12-31T22:00:00Z",
        "groupItemTitle": "100,000", "outcomePrices": "[\"0.41\",\"0.59\"]", "volumeNum": 98000.5,
        "active": True, "closed": False,
    }
    m.update(kw)
    return m


def poly_event(markets=None, slug="bitcoin-price-dec-31-2026", title="Bitcoin price on Dec 31, 2026"):
    return {
        "slug": slug, "title": title, "description": "", "resolutionSource": "https://www.cfbenchmarks.com",
        "tags": [{"label": "Crypto"}], "markets": markets if markets is not None else [poly_market()],
    }


def polyus_market(slug="bitcoin-above-100k-dec-31-2026", rules=POLY_RULES, sides=None, **kw):
    """A Polymarket US gateway market. Default is a binary Yes/No market; pass `sides` for moneylines."""
    m = {
        "id": f"id-{slug}", "slug": slug, "question": "Will Bitcoin be above $100,000 on December 31, 2026?",
        "description": rules, "endDate": "2026-12-31T22:00:00Z", "category": "crypto", "marketType": "binary",
        "active": True, "closed": False,
        "marketSides": sides if sides is not None else [
            {"id": f"{slug}-yes", "identifier": "yes", "description": "Yes", "price": "0.41", "long": True},
            {"id": f"{slug}-no", "identifier": "no", "description": "No", "price": "0.59", "long": False},
        ],
    }
    m.update(kw)
    return m


def polyus_moneyline(slug="aec-nba-lal-bos-2026-12-25", teams=(("Lakers", "LAL", "0.45"), ("Celtics", "BOS", "0.55"))):
    """A two-sided moneyline: one side per team (usvenue turns each into its own Market)."""
    sides = [
        {"id": f"{slug}-{abbr.lower()}", "identifier": abbr.lower(), "description": name, "price": price,
         "long": i == 0, "team": {"name": name, "abbreviation": abbr}}
        for i, (name, abbr, price) in enumerate(teams)
    ]
    return polyus_market(
        slug=slug, question="Lakers vs. Celtics", description="Resolves to the team that wins the game. Source: NBA.",
        category="sports", marketType="moneyline", sides=sides,
    )


class FakeVenues:
    """Routes clause.http.Http.get_json to in-memory payloads. Mutate .kalshi_events / .poly_events between syncs."""

    def __init__(self):
        self.kalshi_events = [kalshi_event()]
        self.poly_events = [poly_event()]
        self.polyus_markets = []  # empty by default so legacy two-venue tests are unaffected
        self.calls: list[tuple[str, dict | None]] = []
        self.overrides: dict[str, object] = {}  # url -> payload, or Exception to raise

    def _status_error(self, url, code):
        req = httpx.Request("GET", url)
        return httpx.HTTPStatusError(f"{code}", request=req, response=httpx.Response(code, request=req))

    def get_json(self, url, params=None, retries=4):
        self.calls.append((url, params))
        for prefix, val in self.overrides.items():
            if url.startswith(prefix) or url == prefix:
                if isinstance(val, Exception):
                    raise val
                return copy.deepcopy(val)
        if url == f"{KALSHI}/events":
            return {"events": copy.deepcopy(self.kalshi_events), "cursor": ""}
        if url.startswith(f"{KALSHI}/markets/"):
            t = url.rsplit("/", 1)[1]
            for ev in self.kalshi_events:
                for m in ev["markets"]:
                    if m["ticker"] == t:
                        return {"market": copy.deepcopy(m)}
            raise self._status_error(url, 404)
        if url.startswith(f"{KALSHI}/events/"):
            et = url.rsplit("/", 1)[1]
            for ev in self.kalshi_events:
                if ev["event_ticker"] == et:
                    e = copy.deepcopy(ev)
                    e.pop("markets", None)
                    return {"event": e}
            raise self._status_error(url, 404)
        if url == f"{GAMMA}/events/keyset":
            return {"events": copy.deepcopy(self.poly_events), "next_cursor": ""}
        if url.startswith(f"{GAMMA}/markets/slug/"):
            slug = url.rsplit("/", 1)[1]
            for ev in self.poly_events:
                for m in ev["markets"]:
                    if m["slug"] == slug:
                        mm = copy.deepcopy(m)
                        e = copy.deepcopy(ev)
                        e.pop("markets", None)
                        mm["events"] = [e]
                        return mm
            raise self._status_error(url, 404)
        if url == f"{GATEWAY}/v1/markets":
            params = params or {}
            self.polyus_page_calls = getattr(self, "polyus_page_calls", 0) + 1
            assert self.polyus_page_calls < 500, "polyus pagination never terminated"
            try:
                offset = int(params.get("offset", 0) or 0)
                limit = int(params.get("limit", 0) or 0) or None
            except (TypeError, ValueError):
                offset, limit = 0, None
            rows = self.polyus_markets[offset:]
            if limit:
                rows = rows[:limit]
            return {"markets": copy.deepcopy(rows)}
        if url.startswith(f"{GATEWAY}/v1/market/slug/"):
            slug = url.rsplit("/", 1)[1]
            for m in self.polyus_markets:
                if m["slug"] == slug:
                    return {"market": copy.deepcopy(m)}
            raise self._status_error(url, 404)
        raise AssertionError(f"unexpected URL in test: {url}")


@pytest.fixture(autouse=True)
def no_background_sync(monkeypatch):
    """`clause mcp` normally starts a background `sync --loop` (real network). Tests opt in explicitly."""
    monkeypatch.setenv("CLAUSE_AUTOSYNC", "0")
    monkeypatch.delenv("CLAUSE_TRUST_STRICT", raising=False)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Retry/backoff and watch loops must never really sleep."""
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Safety net: any httpx.Client request that is not explicitly mocked fails loudly."""
    def boom(self, *a, **k):
        raise AssertionError("real network access attempted in a test")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", boom)


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = tmp_path / "clause.db"
    monkeypatch.setenv("CLAUSE_DB", str(p))
    return p


@pytest.fixture
def venues(monkeypatch):
    v = FakeVenues()
    monkeypatch.setattr(Http, "get_json", lambda self, url, params=None, retries=4: v.get_json(url, params, retries))
    return v


class Result:
    def __init__(self, r):
        self.r = r
        self.exit_code = r.exit_code
        self.stdout = r.stdout
        try:
            self.stderr = r.stderr
        except ValueError:
            self.stderr = ""
        self.output = r.output
        self.exception = r.exception

    def json(self):
        return json.loads(self.stdout)

    def rows(self):
        """The `items` of a list-style --json envelope (asserts the envelope)."""
        j = self.json()
        assert isinstance(j, dict) and j["schema_version"] == 1 and set(j) == {"schema_version", "items"}, j
        return j["items"]

    def jsonl(self):
        return [json.loads(l) for l in self.stdout.splitlines() if l.strip()]


@pytest.fixture
def cli(db):
    runner = CliRunner()

    def run(*args, expect=None):
        res = Result(runner.invoke(app, [str(a) for a in args]))
        # Hard rule for every invocation: never a Python traceback, never an unhandled exception.
        assert "Traceback" not in res.output, res.output
        assert "Traceback" not in res.stderr
        assert res.exception is None or isinstance(res.exception, SystemExit), repr(res.exception)
        if expect is not None:
            assert res.exit_code == expect, f"exit {res.exit_code} != {expect}\n{res.output}"
        return res

    return run


@pytest.fixture
def synced(cli, venues):
    cli("sync", expect=0)
    return venues


# ------------------------------------------------------------------ v0.2 helpers

SCHEMA_PATH = __import__("pathlib").Path(__file__).resolve().parent.parent / "src" / "clause" / "schema.json"


def assert_schema(obj, kind: str | None = None) -> None:
    """Validate a --json output / JSONL event against src/clause/schema.json (no-op until that file exists).

    The schema may be one document with the shapes under $defs; `kind` selects a def (e.g. "pairs", "check",
    "rules", "event", "error"). With no usable def the whole root schema is used.
    """
    if not SCHEMA_PATH.exists():
        return
    import jsonschema
    schema = json.loads(SCHEMA_PATH.read_text())
    defs = schema.get("$defs") or schema.get("definitions") or {}
    target = schema
    if kind and kind in defs:
        target = {"$schema": schema.get("$schema"), "$defs": defs, "$ref": f"#/$defs/{kind}"}
    jsonschema.validate(obj, target)
