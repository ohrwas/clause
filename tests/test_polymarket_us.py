from __future__ import annotations

import httpx
import pytest

from clause.models import ClauseError, VenueError, parse_ref, parse_venue
from clause.venues import fetch_market, iter_markets, polymarket_us


def side(desc, price, abbr=None, long=True):
    s = {"description": desc, "price": price, "long": long}
    if abbr:
        s["team"] = {"abbreviation": abbr, "name": desc}
    return s


def mkt(slug="aec-nba-orl-was-2026-11-28", sides=None, **kw):
    m = {
        "id": "7", "slug": slug, "question": "Who wins?", "description": "Rules here. ", "endDate": "2026-12-12T22:00:00Z",
        "category": "sports", "active": True, "closed": False,
        "marketSides": sides if sides is not None else [side("Magic", "0.64", "orl"), side("Wizards", "0.37", "was", False)],
    }
    m.update(kw)
    return m


class FakeHttp:
    def __init__(self, pages=None, by_path=None):
        self.pages, self.by_path, self.calls = pages or [], by_path or {}, []

    def get_json(self, url, params=None, retries=4):
        self.calls.append((url, dict(params or {})))
        if "/markets" in url and "/market/" not in url:
            off = (params or {}).get("offset", 0)
            return self.pages[min(off // polymarket_us.PAGE, len(self.pages) - 1)] if self.pages else {"markets": []}
        path = url.split("/v1/")[1]
        if path not in self.by_path:
            req = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
        return self.by_path[path]


def test_moneyline_expands_one_market_per_side():
    out = polymarket_us.normalize(mkt())
    assert [m.id for m in out] == ["aec-nba-orl-was-2026-11-28.orl", "aec-nba-orl-was-2026-11-28.was"]
    assert [m.outcome for m in out] == ["Magic", "Wizards"]
    assert [m.yes_price for m in out] == [0.64, 0.37]
    m = out[0]
    assert (m.venue, m.ref, m.rules, m.status, m.category) == ("polyus", "polyus:aec-nba-orl-was-2026-11-28.orl", "Rules here.", "active", "sports")
    assert m.url == "https://polymarket.us/event/aec-nba-orl-was-2026-11-28"
    assert m.close_time == "2026-12-12T22:00:00Z"


def test_yes_no_stays_single():
    out = polymarket_us.normalize(mkt(slug="fut-x", title="Team X", sides=[side("Yes", "0.3"), side("No", "0.7", long=False)]))
    assert len(out) == 1 and out[0].id == "fut-x" and out[0].yes_price == 0.3 and out[0].outcome == "Team X"


def test_side_keys_stable_and_valid():
    out = polymarket_us.normalize(mkt(sides=[side("Over", "0.5"), side("Under", "0.5")]))
    assert [m.id.split(".")[-1] for m in out] == ["over", "under"]
    out = polymarket_us.normalize(mkt(sides=[dict(side("+1.50", "0.5"), id="1"), dict(side("-1.50", "0.5"), id="2")]))
    assert len({m.id for m in out}) == 2
    ts = [dict(side("Tigers", "0.5"), id="11"), dict(side("Tigers", "0.6"), id="12")]
    dup = polymarket_us.normalize(mkt(sides=ts))
    assert [m.id.split(".")[-1] for m in dup] == ["s11", "s12"]
    # reordering the payload must not swap which key points at which side
    rev = {m.id: m.yes_price for m in polymarket_us.normalize(mkt(sides=ts[::-1]))}
    assert rev == {m.id: m.yes_price for m in dup}
    with pytest.raises(KeyError):  # no abbreviation, no ids, same name: refuse rather than guess by position
        polymarket_us.normalize(mkt(sides=[side("Tigers", "0.5"), side("Tigers", "0.5")]))
    weird = polymarket_us.normalize(mkt(sides=[side("A B/C!", "0.5"), side("D", "0.5")]))
    for m in weird:
        parse_ref(m.ref)  # must be a valid ref


def test_bad_price_is_none_and_missing_slug_raises():
    assert polymarket_us.normalize(mkt(sides=[side("A", "x"), side("B", None)]))[0].yes_price is None
    with pytest.raises(KeyError):
        polymarket_us.normalize({"question": "no slug"})


def test_iter_markets_paginates_skips_closed_and_bad(monkeypatch):
    monkeypatch.setattr(polymarket_us, "PAGE", 2)
    pages = [
        {"markets": [dict(mkt("a"), id="1"), dict(mkt("b", closed=True), id="2")]},
        {"markets": [{"id": "3", "question": "bad"}, dict(mkt("c"), id="4")]},
        {"markets": [dict(mkt("d"), id="5")]},
    ]
    skipped = []
    http = FakeHttp(pages)
    ids = [m.id for m in iter_markets(http, "polyus", on_skip=skipped.append)]
    assert ids == ["a.orl", "a.was", "c.orl", "c.was", "d.orl", "d.was"]
    assert len(skipped) == 1 and "polyus market skipped" in skipped[0]
    assert [c[1]["offset"] for c in http.calls] == [0, 2, 4]
    assert http.calls[0][1]["active"] == "true" and http.calls[0][1]["closed"] == "false"


def test_iter_markets_stops_when_offset_ignored(monkeypatch):
    monkeypatch.setattr(polymarket_us, "PAGE", 2)
    page = {"markets": [dict(mkt("a"), id="1"), dict(mkt("b"), id="2")]}
    http = FakeHttp([page])
    assert len(list(iter_markets(http, "polyus"))) == 4
    assert len(http.calls) == 2


def test_iter_markets_malformed_responses():
    with pytest.raises(VenueError):
        list(iter_markets(FakeHttp([["not", "a", "dict"]]), "polyus"))
    with pytest.raises(VenueError):
        list(iter_markets(FakeHttp([{"markets": "nope"}]), "polyus"))
    assert list(iter_markets(FakeHttp([{}]), "polyus")) == []


def test_fetch_market_variants():
    m = mkt()
    http = FakeHttp(by_path={"market/slug/aec-nba-orl-was-2026-11-28": {"market": m}, "market/id/7": {"market": m}})
    assert fetch_market(http, "polyus", "aec-nba-orl-was-2026-11-28.was").outcome == "Wizards"
    assert fetch_market(http, "polyus", "aec-nba-orl-was-2026-11-28.orl").yes_price == 0.64
    with pytest.raises(VenueError, match="2 sides"):
        fetch_market(http, "polyus", "7")
    with pytest.raises(VenueError, match="no side 'zzz'"):
        fetch_market(http, "polyus", "aec-nba-orl-was-2026-11-28.zzz")
    with pytest.raises(VenueError, match="no market"):
        fetch_market(http, "polyus", "nope")


def test_fetch_single_and_bad_payload():
    single = mkt(slug="fut-x", sides=[side("Yes", "0.3"), side("No", "0.7", long=False)])
    http = FakeHttp(by_path={"market/slug/fut-x": {"market": single}, "market/slug/bad": {"market": {"question": "x"}}})
    assert fetch_market(http, "polyus", "fut-x").id == "fut-x"
    with pytest.raises(VenueError, match="unexpected response"):
        fetch_market(http, "polyus", "bad")


def test_refs_and_venue_aliases():
    for p in ("polyus", "pmus", "polymarket-us", "POLYUS"):
        assert parse_ref(f"{p}:aec-nba-a-b-2026-11-28.orl") == ("polyus", "aec-nba-a-b-2026-11-28.orl")
        assert parse_venue(p) == "polyus"
    assert parse_ref("https://polymarket.us/event/aec-nba-a-b-2026-11-28") == ("polyus", "aec-nba-a-b-2026-11-28")
    assert parse_ref("https://polymarket.com/event/some-slug") == ("poly", "some-slug")
    assert parse_ref("poly:abc") == ("poly", "abc") and parse_ref("KXFOO-1") == ("kalshi", "KXFOO-1")
    with pytest.raises(ClauseError):
        parse_ref("polyus:")
    with pytest.raises(ClauseError):
        parse_ref("https://polymarket.us/other/x")


def test_non_string_fields_are_coerced():
    m = polymarket_us.normalize(mkt(question=123, description=None, endDate=20261212, category=7))[0]
    assert (m.title, m.rules, m.close_time, m.category) == ("123", "", "20261212", "7")


def test_pagination_without_ids_continues(monkeypatch):
    monkeypatch.setattr(polymarket_us, "PAGE", 1)
    noid = lambda slug: {k: v for k, v in mkt(slug).items() if k != "id"}
    pages = [{"markets": [noid("a")]}, {"markets": [noid("b")]}, {"markets": [noid("c")]}, {"markets": []}]
    ids = [m.id for m in iter_markets(FakeHttp(pages), "polyus")]
    assert [i.split(".")[0] for i in ids[::2]] == ["a", "b", "c"]
