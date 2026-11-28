from clause.models import Market, parse_ref
from clause.store import Store
from clause.venues import kalshi, polymarket


def market(rules="Resolves Yes if X by June 1, 2026. Source: https://ap.org", mid="poly-x"):
    return Market(venue="poly", id=mid, event_id="ev", event_title="Event", title="Will X?", outcome=None, rules=rules)


def test_store_records_rule_change_and_versions(tmp_path):
    s = Store(tmp_path / "t.db")
    first = s.upsert_markets([market()], at="2026-01-01T00:00:00+00:00")
    assert first["new"] == 1 and first["changed"] == 0
    same = s.upsert_markets([market()], at="2026-01-02T00:00:00+00:00")
    assert same["changed"] == 0
    changed = s.upsert_markets([market(rules="Resolves Yes if X by June 30, 2026. Source: https://ap.org")], at="2026-01-03T00:00:00+00:00")
    assert changed["changed"] == 1
    assert len(s.versions("poly:poly-x")) == 2
    assert s.changes(None, 10)[0]["ref"] == "poly:poly-x"
    assert s.changes("2026-01-04T00:00:00+00:00", 10) == []


def test_duplicate_ref_in_one_sync_is_not_a_change(tmp_path):
    s = Store(tmp_path / "t.db")
    stats = s.upsert_markets([market(), market()])
    assert stats["new"] == 1 and stats["changed"] == 0


def test_risk_flags_persisted(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_markets([market(rules="Resolves if announced by June 1, 2026 per credible reporting.")])
    row = s.get("poly:poly-x")
    assert row["risk_score"] > 0 and "CREDIBLE_REPORTING" in row["flags"]
    assert s.flagged(None, 1, "CREDIBLE_REPORTING", None, 10)[0]["ref"] == "poly:poly-x"


def test_parse_ref_forms():
    assert parse_ref("kalshi:KXHIGHNY-26NOV28-T50") == ("kalshi", "KXHIGHNY-26NOV28-T50")
    assert parse_ref("pm:some-slug") == ("poly", "some-slug")
    assert parse_ref("KXFED-26DEC") == ("kalshi", "KXFED-26DEC")
    assert parse_ref("some-slug") == ("poly", "some-slug")
    assert parse_ref("https://polymarket.com/event/xi-out/xi-out-2027?tid=1") == ("poly", "xi-out-2027")


def test_kalshi_normalize_strips_boilerplate_and_placeholder_sources():
    m = {
        "ticker": "KX-1", "event_ticker": "KX", "title": "T", "yes_sub_title": "Over 5",
        "rules_primary": "If over 5, Yes.",
        "rules_secondary": "Postponed games resolve later.\n\nKalshi is not affiliated with the NCAA.",
        "close_time": "2026-12-01T00:00:00Z", "status": "active",
        "yes_bid_dollars": "0.0100", "yes_ask_dollars": "0.9900", "last_price_dollars": "0.0000", "volume_fp": "10",
    }
    ev = {"title": "Game", "series_ticker": "KXS", "settlement_sources": [{"name": "ESPN", "url": "https://espn.com"}, {"name": "", "url": "https://kalshi.com/"}]}
    out = kalshi.normalize(m, ev)
    assert "not affiliated" not in out.rules
    assert out.sources == ["ESPN (https://espn.com)"]
    assert out.yes_price is None  # empty 1c/99c book is not a price
    assert out.ref == "kalshi:KX-1"


def test_polymarket_normalize():
    m = {"slug": "s", "question": "Q?", "description": "D", "resolutionSource": "", "outcomePrices": '["0.25","0.75"]', "active": True, "endDate": "2026-12-31T00:00:00Z", "volumeNum": 5}
    ev = {"slug": "ev", "title": "E", "resolutionSource": "https://ap.org", "tags": [{"label": "Politics"}]}
    out = polymarket.normalize(m, ev)
    assert out.yes_price == 0.25 and out.sources == ["https://ap.org"] and out.category == "Politics"
    assert out.url == "https://polymarket.com/event/ev" and out.status == "active"


# ------------------------------------------------------------------ hardening

import sqlite3

import httpx
import pytest

from clause.http import _retry_after
from clause.models import ClauseError, VenueError, parse_venue


def test_reverted_rules_stay_in_history(tmp_path):
    s = Store(tmp_path / "t.db")
    for i, r in enumerate(("rule A", "rule B", "rule A")):
        s.upsert_markets([market(rules=r)], at=f"2026-01-0{i + 1}T00:00:00+00:00")
    assert [v["text"] for v in s.versions("poly:poly-x")] == ["rule A", "rule B", "rule A"]
    assert len(s.changes(None, 10)) == 2


def test_search_wildcards_are_literal(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_markets([market(mid="AB1"), market(mid="A_1")])
    assert [r["id"] for r in s.search("A_1")] == ["A_1"]
    assert s.search("%") == []


def test_failed_source_keeps_already_read_markets(tmp_path):
    s = Store(tmp_path / "t.db")

    def source():
        yield market(mid="one")
        yield market(mid="two")
        raise httpx.ReadTimeout("boom")

    with pytest.raises(httpx.ReadTimeout) as ei:
        s.upsert_markets(source())
    assert ei.value.partial_stats["seen"] == 2
    assert s.counts()["poly"] == 2


def test_upsert_match_rekeys_old_id_and_keeps_label(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_match("m_old", "kalshi:K", "poly:P", 0.9, [])
    s.set_match_status("m_old", "confirmed")
    s.upsert_match("m_new", "kalshi:K", "poly:P", 0.95, [{"code": "X"}])
    assert s.get_match("m_old") is None
    r = s.get_match("m_new")
    assert r["status"] == "confirmed" and r["score"] == 0.95 and s.counts()["matches"] == 1


def test_stale_markets_hidden_from_search_flags_and_match(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_markets([market(mid="old", rules="Resolves if announced by June 1, 2026 per credible reporting.")], at="2026-01-01T00:00:00+00:00")
    s.upsert_markets([market(mid="new")], at="2026-01-02T00:00:00+00:00")
    assert s.mark_stale("poly", "2026-01-02T00:00:00+00:00") == 1
    assert [r["id"] for r in s.search("Will")] == ["new"]
    assert s.flagged(None, 1, None, None, 10) == []
    assert [m["id"] for m in s.all_markets("poly")] == ["new"]
    assert s.get("poly:old")["status"] == "stale"  # still readable by ref


def test_old_schema_is_migrated(tmp_path):
    p = tmp_path / "old.db"
    db = sqlite3.connect(p)
    db.executescript(
        "CREATE TABLE rule_texts(hash TEXT PRIMARY KEY, text TEXT NOT NULL);"
        "CREATE TABLE rule_versions(ref TEXT, hash TEXT, first_seen TEXT, PRIMARY KEY(ref, hash));"
        "INSERT INTO rule_texts VALUES ('h1','a'),('h2','b');"
        "INSERT INTO rule_versions VALUES ('poly:x','h1','2026-01-01'),('poly:x','h2','2026-01-02');"
    )
    db.commit()
    db.close()
    s = Store(p)
    assert [v["hash"] for v in s.versions("poly:x")] == ["h1", "h2"]
    s.db.execute("INSERT INTO rule_versions(ref, hash, first_seen) VALUES ('poly:x','h1','2026-01-03')")  # revert allowed now


def test_store_path_errors_are_clean(tmp_path):
    with pytest.raises(ClauseError, match="directory"):
        Store(tmp_path)
    bad = tmp_path / "bad.db"
    bad.write_text("this is not a sqlite database at all, just text padding " * 10)
    with pytest.raises(ClauseError, match="corrupt"):
        Store(bad)


def test_parse_ref_rejects_malformed_and_normalizes():
    for bad in ("", "  ", "kalshi:", "poly:", "foo:bar", "poly:../x", "poly:a b", "https://kalshi.com/markets/x", "https://polymarket.com/profile/x"):
        with pytest.raises(ClauseError):
            parse_ref(bad)
    assert parse_ref("kalshi:kxfoo-1") == ("kalshi", "KXFOO-1")
    with pytest.raises(ClauseError):
        parse_venue("nope")
    assert parse_venue("PM") == "poly"


def test_kalshi_fetch_uses_event_as_listed_in_the_bulk_feed():
    B = kalshi.BASE
    mk = {"ticker": "KX-1", "event_ticker": "KX", "title": "T", "rules_primary": "R"}
    single = {"event": {"event_ticker": "KX", "series_ticker": "KXS", "title": "E", "settlement_sources": [{"name": "outlets in <area>", "url": ""}]}}
    listed = {"events": [{"event_ticker": "KX", "series_ticker": "KXS", "title": "E", "settlement_sources": [{"name": "outlets in", "url": ""}], "markets": [mk]}]}
    h = _FakeHttp({f"{B}/markets/KX-1": {"market": mk}, f"{B}/events/KX": single, f"{B}/events": listed})
    from_feed = list(kalshi.iter_markets(h))[0]
    assert kalshi.fetch_market(h, "KX-1").rules_hash == from_feed.rules_hash
    h.routes[f"{B}/events"] = {"events": []}  # not in the open feed: fall back to the single-event view
    assert kalshi.fetch_market(h, "KX-1").sources == ["outlets in <area>"]


class _FakeHttp:
    def __init__(self, routes):
        self.routes = routes

    def get_json(self, url, params=None, retries=4):
        r = self.routes[url]
        if isinstance(r, Exception):
            raise r
        return r


def _404(url):
    req = httpx.Request("GET", url)
    return httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))


def test_polymarket_event_slug_resolves_single_market_or_lists_choices():
    g = polymarket.GAMMA
    one = {"slug": "ev", "title": "E", "markets": [{"slug": "only", "question": "Q", "description": "D"}]}
    many = {"slug": "ev", "title": "E", "markets": [{"slug": "a"}, {"slug": "b"}]}
    h = _FakeHttp({f"{g}/markets/slug/ev": _404("u"), f"{g}/events/slug/ev": one})
    assert polymarket.fetch_market(h, "ev").id == "only"
    h.routes[f"{g}/events/slug/ev"] = many
    with pytest.raises(VenueError, match="a, b"):
        polymarket.fetch_market(h, "ev")


def test_iter_markets_skips_malformed_and_rejects_non_dict():
    skipped = []
    page = {"events": [{"event_ticker": "E", "markets": [{"nope": 1}, {"ticker": "KX-1", "title": "T"}]}]}
    h = _FakeHttp({f"{kalshi.BASE}/events": page})
    got = list(kalshi.iter_markets(h, on_skip=skipped.append))
    assert [m.id for m in got] == ["KX-1"] and len(skipped) == 1
    with pytest.raises(VenueError):
        list(kalshi.iter_markets(_FakeHttp({f"{kalshi.BASE}/events": ["x"]})))


def test_retry_after_is_clamped():
    assert _retry_after("-5", 0) == 0.0
    assert _retry_after("nan", 2) == 4.0
    assert _retry_after("9999", 0) == 30.0
    assert _retry_after("inf", 0) == 30.0
