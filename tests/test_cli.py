"""CLI behaviour tests, written from README / --help. All network is faked (see conftest.py)."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import (
    GAMMA, KALSHI, KALSHI_RULES, POLY_RULES, RISKY_RULES,
    kalshi_event, kalshi_market, poly_event, poly_market,
)

def has_error(j) -> bool:
    """An error is reported either at top level or nested under a venue/errors entry."""
    if not isinstance(j, dict):
        return False
    if j.get("error") or j.get("errors"):
        assert j.get("schema_version") == 1 or j.get("errors")
        return True
    return any(isinstance(v, dict) and v.get("error") for v in j.values())


K_REF = "kalshi:KXBTC-26DEC31-T100000"
P_REF = "poly:bitcoin-above-100k-dec-31-2026"

ALL_HELP = [
    [], ["sync"], ["search"], ["status"], ["rules"], ["flags"], ["diff"], ["changes"],
    ["watch"], ["watch", "add"], ["watch", "remove"], ["watch", "list"], ["watch", "run"],
    ["match"], ["match", "run"], ["match", "list"], ["match", "show"], ["match", "confirm"],
    ["match", "reject"], ["match", "export"],
]


# ------------------------------------------------------------------ help / version


@pytest.mark.parametrize("path", ALL_HELP, ids=lambda p: " ".join(p) or "root")
def test_help_works_everywhere(cli, path):
    r = cli(*path, "--help", expect=0)
    assert "Usage" in r.output


def test_no_args_shows_usage_not_traceback(cli):
    r = cli()
    assert "Usage" in r.output


def test_version(cli):
    assert cli("--version", expect=0).stdout.strip()


# ------------------------------------------------------------------ empty DB


def test_empty_db_status_json(cli):
    d = cli("status", "--json", expect=0).json()
    assert d["kalshi"] == 0 and d["poly"] == 0 and d["changes"] == 0 and d["matches"] == 0
    assert d["watchlist"] == []


def test_empty_db_status_human(cli, db):
    r = cli("status", expect=0)
    assert str(db) in "".join(r.output.split()) and "markets" in r.output


@pytest.mark.parametrize("args", [["search", "bitcoin"], ["flags"], ["changes"], ["match", "list"]])
def test_empty_db_list_commands_json_is_empty_list(cli, args):
    assert cli(*args, "--json", expect=0).rows() == []


@pytest.mark.parametrize("args", [["search", "bitcoin"], ["flags"], ["changes"], ["match", "list"], ["watch", "list"]])
def test_empty_db_list_commands_human_friendly(cli, args):
    r = cli(*args, expect=0)
    assert r.output.strip()


def test_empty_db_export_is_valid_json(cli):
    d = cli("match", "export", expect=0).json()
    assert d["matches"] == []


def test_match_run_before_sync_fails_cleanly(cli):
    r = cli("match", "run")
    assert r.exit_code != 0 and "sync" in r.output.lower()


def test_match_run_before_sync_json_error(cli):
    r = cli("match", "run", "--json")
    assert r.exit_code != 0
    assert "error" in r.json()


def test_match_run_with_only_one_venue_synced(cli, venues):
    cli("sync", "--venue", "kalshi", expect=0)
    r = cli("match", "run", "--json")
    assert r.exit_code != 0 and "error" in r.json()


# ------------------------------------------------------------------ sync


def test_sync_json_reports_counts(cli, venues):
    d = cli("sync", "--json", expect=0).json()
    assert d["kalshi"]["seen"] == 1 and d["kalshi"]["new"] == 1 and d["kalshi"]["changed"] == 0
    assert d["poly"]["seen"] == 1 and d["poly"]["new"] == 1


def test_sync_human(cli, venues):
    r = cli("sync", expect=0)
    assert "kalshi" in r.output and "poly" in r.output and "new" in r.output


@pytest.mark.parametrize("v", ["kalshi", "poly"])
def test_sync_single_venue(cli, venues, v):
    d = cli("sync", "--venue", v, "--json", expect=0).json()
    assert set(d) == {"schema_version", v}


def test_sync_invalid_venue_is_clean_error(cli, venues):
    r = cli("sync", "--venue", "nope")
    assert r.exit_code != 0
    assert "venue" in r.output.lower()


def test_sync_invalid_venue_json_error(cli, venues):
    r = cli("sync", "--venue", "nope", "--json")
    assert r.exit_code != 0
    assert "error" in r.json()


def test_sync_max_events(cli, venues):
    venues.kalshi_events = [
        kalshi_event([kalshi_market(f"KX-{i}")], event_ticker=f"EV{i}") for i in range(5)
    ]
    d = cli("sync", "--venue", "kalshi", "--max-events", "2", "--json", expect=0).json()
    assert d["kalshi"]["seen"] == 2


def test_sync_idempotent(cli, venues):
    cli("sync", expect=0)
    d = cli("sync", "--json", expect=0).json()
    assert d["kalshi"]["new"] == 0 and d["kalshi"]["changed"] == 0


def test_sync_skips_closed_polymarket_markets(cli, venues):
    venues.poly_events = [poly_event([poly_market(), poly_market("closed-one", closed=True)])]
    d = cli("sync", "--venue", "poly", "--json", expect=0).json()
    assert d["poly"]["seen"] == 1


def test_sync_http_500_exhausted_is_clean(cli, venues):
    venues.overrides[f"{KALSHI}/events"] = venues._status_error(f"{KALSHI}/events", 503)
    r = cli("sync", "--venue", "kalshi")
    assert r.exit_code != 0 and "error" in r.output.lower()


def test_sync_timeout_is_clean_json(cli, venues):
    venues.overrides[f"{GAMMA}/events/keyset"] = httpx.ReadTimeout("timed out")
    r = cli("sync", "--venue", "poly", "--json")
    assert r.exit_code != 0
    assert has_error(r.json())


def test_sync_connect_error_is_clean(cli, venues):
    venues.overrides[f"{KALSHI}/events"] = httpx.ConnectError("no route")
    r = cli("sync", "--venue", "kalshi")
    assert r.exit_code != 0


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"events": None},
        {"events": [{"markets": None}]},
        {"events": [{"event_ticker": "E", "markets": [{"ticker": "KX-1"}]}]},  # market missing nearly every field
        {"events": [{"event_ticker": "E", "markets": [{"ticker": "KX-2", "rules_primary": None, "yes_bid_dollars": "abc"}]}]},
    ],
    ids=["empty", "events-null", "markets-null", "sparse-market", "garbage-values"],
)
def test_sync_kalshi_partial_payloads_never_traceback(cli, venues, payload):
    venues.overrides[f"{KALSHI}/events"] = payload
    r = cli("sync", "--venue", "kalshi", "--json")
    assert r.exit_code in (0, 1)
    if r.exit_code == 0:
        r.json()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"events": [{"markets": None}]},
        {"events": [{"slug": "e", "markets": [{"slug": "m"}]}]},
        {"events": [{"slug": "e", "markets": [{"slug": "m2", "outcomePrices": "not json", "volumeNum": "x", "active": True}]}]},
        {"events": [{"slug": "e", "markets": [{"slug": "m3", "outcomePrices": "[]"}]}]},
        {"events": [{"slug": "e", "markets": [{"slug": "m4", "outcomePrices": "[\"0.3\"]", "tags": None}], "tags": None}]},
    ],
    ids=["empty", "markets-null", "sparse", "bad-prices", "empty-prices", "tags-null"],
)
def test_sync_poly_partial_payloads_never_traceback(cli, venues, payload):
    venues.overrides[f"{GAMMA}/events/keyset"] = payload
    r = cli("sync", "--venue", "poly", "--json")
    assert r.exit_code in (0, 1)
    if r.exit_code == 0:
        r.json()


def test_sync_non_dict_payload_never_traceback(cli, venues):
    venues.overrides[f"{KALSHI}/events"] = ["not", "a", "dict"]
    r = cli("sync", "--venue", "kalshi", "--json")
    assert r.exit_code != 0
    assert has_error(r.json())


def test_sync_pagination_follows_cursor(cli, venues, monkeypatch):
    pages = {
        None: {"events": [kalshi_event([kalshi_market("KX-A")], event_ticker="A")], "cursor": "c1"},
        "c1": {"events": [kalshi_event([kalshi_market("KX-B")], event_ticker="B")], "cursor": ""},
    }
    orig = venues.get_json

    def paged(url, params=None, retries=4):
        if url == f"{KALSHI}/events":
            return pages[(params or {}).get("cursor")]
        return orig(url, params, retries)

    monkeypatch.setattr(venues, "get_json", paged)
    d = cli("sync", "--venue", "kalshi", "--json", expect=0).json()
    assert d["kalshi"]["seen"] == 2


# ------------------------------------------------------------------ search / status


def test_search_finds_synced_markets(cli, synced):
    rows = cli("search", "bitcoin", "--json", expect=0).rows()
    refs = {r["ref"] for r in rows}
    assert refs == {K_REF, P_REF}


def test_search_human_shows_refs(cli, synced):
    r = cli("search", "bitcoin", expect=0)
    assert "kalshi:KXBTC" in r.output.replace("\n", "")


def test_search_venue_filter(cli, synced):
    rows = cli("search", "bitcoin", "--venue", "poly", "--json", expect=0).rows()
    assert {r["ref"] for r in rows} == {P_REF}


def test_search_limit(cli, synced):
    assert len(cli("search", "bitcoin", "--limit", "1", "--json", expect=0).rows()) == 1


def test_search_no_match(cli, synced):
    assert cli("search", "zzzzqqq", "--json", expect=0).rows() == []
    assert "No matches" in cli("search", "zzzzqqq", expect=0).output


def test_search_invalid_venue(cli, synced):
    r = cli("search", "bitcoin", "--venue", "bogus")
    assert r.exit_code != 0 and "venue" in r.output.lower()


def test_search_special_characters_do_not_crash(cli, synced):
    for q in ["100%", "a_b", "'; DROP TABLE markets;--", "\"", "*", "(", "ünï"]:
        r = cli("search", q)
        assert r.exit_code == 0, (q, r.output)


def test_status_after_sync(cli, synced):
    d = cli("status", "--json", expect=0).json()
    assert d["kalshi"] == 1 and d["poly"] == 1


def test_status_honours_db_option(cli, tmp_path):
    other = tmp_path / "other.db"
    d = cli("--db", other, "status", "--json", expect=0).json()
    assert d["db"] == str(other)


def test_db_in_missing_directory_is_created_or_clean_error(cli, tmp_path):
    r = cli("--db", tmp_path / "a" / "b" / "x.db", "status", "--json")
    assert r.exit_code in (0, 1)


# ------------------------------------------------------------------ rules


def test_rules_after_sync_json(cli, synced):
    d = cli("rules", K_REF, "--json", expect=0).json()
    assert d["ref"] == K_REF
    assert d["rules"].startswith("If the price of Bitcoin")
    assert "score" in d["analysis"] and "flags" in d["analysis"]
    assert 0 <= d["analysis"]["score"] <= 100


def test_rules_human(cli, synced):
    r = cli("rules", K_REF, expect=0)
    assert "Risk score" in r.output and "Rules" in r.output


def test_rules_no_text(cli, synced):
    d = cli("rules", K_REF, "--no-text", "--json", expect=0).json()
    assert "rules" not in d


def test_rules_live_without_sync_fetches_kalshi(cli, venues):
    d = cli("rules", K_REF, "--json", expect=0).json()
    assert d["ref"] == K_REF
    assert any(u.endswith("/markets/KXBTC-26DEC31-T100000") for u, _ in venues.calls)


def test_rules_live_without_sync_fetches_poly(cli, venues):
    d = cli("rules", P_REF, "--json", expect=0).json()
    assert d["ref"] == P_REF


def test_rules_polymarket_url(cli, venues):
    d = cli("rules", "https://polymarket.com/event/bitcoin-price-dec-31-2026/bitcoin-above-100k-dec-31-2026?tid=1", "--json", expect=0).json()
    assert d["ref"] == P_REF


def test_rules_live_flag_refetches(cli, synced):
    n = len(synced.calls)
    cli("rules", K_REF, "--live", "--json", expect=0)
    assert len(synced.calls) > n


def test_rules_cached_does_not_hit_network(cli, synced):
    n = len(synced.calls)
    cli("rules", K_REF, "--json", expect=0)
    assert len(synced.calls) == n


def test_rules_flags_risky_text(cli, venues):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules=RISKY_RULES)])]
    d = cli("rules", K_REF, "--json", expect=0).json()
    codes = {f["code"] for f in d["analysis"]["flags"]}
    assert "DISCRETION" in codes and "CREDIBLE_REPORTING" in codes
    assert d["analysis"]["score"] > 0


def test_rules_is_deterministic(cli, synced):
    a = cli("rules", K_REF, "--json", expect=0).stdout
    b = cli("rules", K_REF, "--json", expect=0).stdout
    assert a == b


def test_rules_404(cli, venues):
    r = cli("rules", "kalshi:NOPE")
    assert r.exit_code == 1 and "404" in r.output


def test_rules_404_json(cli, venues):
    r = cli("rules", "poly:does-not-exist", "--json")
    assert r.exit_code == 1 and "error" in r.json()


def test_rules_timeout(cli, venues):
    venues.overrides[f"{KALSHI}/markets/"] = httpx.ReadTimeout("slow")
    r = cli("rules", K_REF)
    assert r.exit_code == 1 and "error" in r.output.lower()


def test_rules_malformed_ref_unknown_venue(cli):
    r = cli("rules", "bogus:thing")
    assert r.exit_code != 0 and "venue" in r.output.lower()


def test_rules_malformed_ref_unknown_venue_json(cli):
    r = cli("rules", "bogus:thing", "--json")
    assert r.exit_code != 0 and "error" in r.json()


@pytest.mark.parametrize("ref", ["", " ", "kalshi:", "poly:", ":", "http://", "https://polymarket.com/"])
def test_rules_degenerate_refs_never_traceback(cli, venues, ref):
    r = cli("rules", ref)
    assert r.exit_code != 0 or True  # exit code is free, no traceback is the rule


def test_rules_kalshi_payload_missing_market_key(cli, venues):
    venues.overrides[f"{KALSHI}/markets/"] = {"nope": 1}
    r = cli("rules", K_REF, "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_rules_kalshi_market_missing_event_ticker(cli, venues):
    venues.overrides[f"{KALSHI}/markets/"] = {"market": {"ticker": "KX-1", "title": "t"}}
    r = cli("rules", "kalshi:KX-1", "--json")
    assert r.exit_code in (0, 1)
    r.json()


def test_rules_poly_payload_missing_slug(cli, venues):
    venues.overrides[f"{GAMMA}/markets/slug/"] = {"question": "q"}
    r = cli("rules", "poly:abc", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_rules_poly_non_dict_payload(cli, venues):
    venues.overrides[f"{GAMMA}/markets/slug/"] = []
    r = cli("rules", "poly:abc", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_rules_poly_events_null(cli, venues):
    venues.overrides[f"{GAMMA}/markets/slug/"] = dict(poly_market("abc"), events=None)
    r = cli("rules", "poly:abc", "--json")
    assert r.exit_code in (0, 1)
    r.json()


def test_rules_poly_numeric_id(cli, venues):
    venues.overrides[f"{GAMMA}/markets/123"] = dict(poly_market("num-market"), events=[{"slug": "e", "title": "E"}])
    d = cli("rules", "poly:123", "--json", expect=0).json()
    assert d["ref"] == "poly:num-market"


def test_rules_markup_in_rules_text_does_not_crash_rich(cli, venues):
    nasty = "Resolves [/bold] Yes if [red]X[/ happens by June 1, 2026. [link=javascript:1]x"
    venues.kalshi_events = [kalshi_event([kalshi_market(rules=nasty, title="[/] weird [bold")])]
    r = cli("rules", K_REF, expect=0)
    assert "weird" in r.output


def test_rules_unicode(cli, venues):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules="Résolution: 東京 temperature ≥ 30°C on June 1, 2026 \U0001F321")])]
    d = cli("rules", K_REF, "--json", expect=0).json()
    assert "東京" in d["rules"]
    cli("rules", K_REF, expect=0)


def test_rules_empty_rules_text(cli, venues):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules="")])]
    d = cli("rules", K_REF, "--json", expect=0).json()
    assert d["analysis"]["score"] >= 0


def test_rules_very_long_text(cli, venues):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules=("Resolves Yes if X occurs by 5 PM on June 1, 2026. " * 5000))])]
    cli("rules", K_REF, "--json", expect=0).json()


# ------------------------------------------------------------------ flags


@pytest.fixture
def risky(cli, venues):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules=RISKY_RULES)])]
    venues.poly_events = [poly_event()]
    cli("sync", expect=0)
    return venues


def test_flags_finds_risky(cli, risky):
    rows = cli("flags", "--json", expect=0).rows()
    assert [r["ref"] for r in rows] == [K_REF]
    assert rows[0]["risk_score"] >= 30
    assert "DISCRETION" in rows[0]["flags"]


def test_flags_filter_by_flag(cli, risky):
    assert len(cli("flags", "--flag", "DISCRETION", "--json", expect=0).rows()) == 1
    assert cli("flags", "--flag", "RANGE_INCLUSIVITY", "--min-score", "0", "--json", expect=0).rows() == []


def test_flags_min_score_filters(cli, risky):
    assert cli("flags", "--min-score", "100", "--json", expect=0).rows() == []


def test_flags_min_score_zero_returns_all(cli, risky):
    assert len(cli("flags", "--min-score", "0", "--json", expect=0).rows()) == 2


def test_flags_venue_filter(cli, risky):
    assert cli("flags", "--venue", "poly", "--min-score", "0", "--json", expect=0).rows()[0]["ref"] == P_REF


def test_flags_query_filter(cli, risky):
    assert cli("flags", "--query", "zzzz", "--min-score", "0", "--json", expect=0).rows() == []
    assert len(cli("flags", "--query", "bitcoin", "--min-score", "0", "--json", expect=0).rows()) == 2


def test_flags_limit(cli, risky):
    assert len(cli("flags", "--min-score", "0", "--limit", "1", "--json", expect=0).rows()) == 1


def test_flags_human(cli, risky):
    assert "DISCRETION" in cli("flags", expect=0).output.replace("\n", "")


def test_flags_human_nothing(cli, risky):
    assert "Nothing matched" in cli("flags", "--min-score", "100", expect=0).output


def test_flags_invalid_venue(cli, risky):
    r = cli("flags", "--venue", "bogus")
    assert r.exit_code != 0 and "venue" in r.output.lower()


def test_flags_unknown_flag_code_returns_empty(cli, risky):
    assert cli("flags", "--flag", "NOT_A_FLAG", "--json", expect=0).rows() == []


def test_flags_non_numeric_min_score_is_usage_error(cli, risky):
    assert cli("flags", "--min-score", "abc").exit_code == 2


# ------------------------------------------------------------------ changes / diff end-to-end

EDITED_RULES = KALSHI_RULES.replace("above $100,000", "above $110,000") + " Prices are rounded to the nearest dollar."


def edit_kalshi(venues, rules=EDITED_RULES):
    venues.kalshi_events = [kalshi_event([kalshi_market(rules=rules)])]


def test_changes_empty_after_single_sync(cli, synced):
    assert cli("changes", "--json", expect=0).rows() == []
    assert "No rule changes" in cli("changes", expect=0).output


def test_second_sync_with_edit_records_change(cli, synced):
    edit_kalshi(synced)
    d = cli("sync", "--json", expect=0).json()
    assert d["kalshi"]["changed"] == 1 and d["poly"]["changed"] == 0
    assert d["kalshi"]["changes"][0]["ref"] == K_REF


def test_second_sync_human_mentions_change(cli, synced):
    edit_kalshi(synced)
    r = cli("sync", expect=0)
    assert "1 rule changes" in r.output.replace("\n", " ") and K_REF in r.output.replace("\n", "")


def test_changes_lists_edit_json_and_human(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    rows = cli("changes", "--json", expect=0).rows()
    assert len(rows) == 1 and rows[0]["ref"] == K_REF and rows[0]["detected_at"]
    assert "KXBTC" in cli("changes", expect=0).output


def test_changes_since_relative(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    for s in ("1h", "24h", "7d", "2w"):
        assert len(cli("changes", "--since", s, "--json", expect=0).rows()) == 1, s


def test_changes_since_iso_past_and_future(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    assert len(cli("changes", "--since", "2000-01-01T00:00:00+00:00", "--json", expect=0).rows()) == 1
    assert len(cli("changes", "--since", "2000-01-01", "--json", expect=0).rows()) == 1
    assert cli("changes", "--since", "2999-01-01T00:00:00+00:00", "--json", expect=0).rows() == []


def test_changes_since_zero_hours_excludes_old(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    # Anything detected before "now" is excluded, results must be valid either way.
    cli("changes", "--since", "0h", "--json", expect=0).rows()


@pytest.mark.parametrize("bad", ["yesterday", "abc", "24", "h", "-5d", "1x", "2026-13-45", "1.5h"])
def test_changes_invalid_since_is_clean_error(cli, synced, bad):
    r = cli("changes", "--since", bad)
    assert r.exit_code != 0, f"--since {bad!r} should be rejected, got exit 0: {r.output}"
    assert "since" in r.output.lower()


def test_changes_invalid_since_json_error(cli, synced):
    r = cli("changes", "--since", "yesterday", "--json")
    assert r.exit_code != 0
    assert "error" in r.json()


def test_changes_limit(cli, synced):
    for i in range(3):
        edit_kalshi(synced, EDITED_RULES + f" Revision {i}.")
        cli("sync", expect=0)
    assert len(cli("changes", "--limit", "2", "--json", expect=0).rows()) == 2
    assert len(cli("changes", "--json", expect=0).rows()) == 3


def test_changes_newest_first(cli, synced):
    for i in range(2):
        edit_kalshi(synced, EDITED_RULES + f" Revision {i}.")
        cli("sync", expect=0)
    rows = cli("changes", "--json", expect=0).rows()
    assert [r["detected_at"] for r in rows] == sorted((r["detected_at"] for r in rows), reverse=True)


def test_whitespace_only_edit_is_not_a_change(cli, synced):
    edit_kalshi(synced, KALSHI_RULES.replace(" ", "  "))
    assert cli("sync", "--json", expect=0).json()["kalshi"]["changed"] == 0


def test_diff_one_ref_sentence_level(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    d = cli("diff", K_REF, "--json", expect=0).json()
    assert d["ref"] == K_REF and len(d["versions"]) == 2 and len(d["diffs"]) == 1
    joined = "\n".join(d["diffs"][0]["diff"])
    assert "$110,000" in joined and "$100,000" in joined
    assert any(l.startswith("+") and "rounded to the nearest dollar" in l for l in d["diffs"][0]["diff"])
    # Sentence-level: the untouched source sentence is not reported as added or removed.
    assert not any(l.startswith(("+", "-")) and "CF Benchmarks BRTI." in l and "rounded" not in l and "$1" not in l
                   for l in d["diffs"][0]["diff"] if not l.startswith(("+++", "---")))


def test_diff_one_ref_human(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    r = cli("diff", K_REF, expect=0)
    assert "Changed at" in r.output and "110,000" in r.output


def test_diff_one_ref_single_version_message(cli, synced):
    r = cli("diff", K_REF, expect=0)
    assert "Only one rules version" in r.output
    d = cli("diff", K_REF, "--json", expect=0).json()
    assert d["diffs"] == [] and len(d["versions"]) == 1


def test_diff_all_shows_every_version_pair(cli, synced):
    for i in range(3):
        edit_kalshi(synced, EDITED_RULES + f" Revision {i}.")
        cli("sync", expect=0)
    assert len(cli("diff", K_REF, "--json", expect=0).json()["diffs"]) == 1
    d = cli("diff", K_REF, "--all", "--json", expect=0).json()
    assert len(d["versions"]) == 4 and len(d["diffs"]) == 3
    assert cli("diff", K_REF, "--all", expect=0).output.count("Changed at") == 3


def test_diff_unknown_market_404(cli, venues):
    r = cli("diff", "kalshi:NOPE")
    assert r.exit_code == 1 and "error" in r.output.lower()


def test_diff_malformed_ref(cli):
    r = cli("diff", "bogus:x", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_diff_two_refs_json(cli, synced):
    d = cli("diff", K_REF, P_REF, "--json", expect=0).json()
    assert d["a"]["ref"] == K_REF and d["b"]["ref"] == P_REF
    assert isinstance(d["rules_differ"], bool)
    assert d["rules_differ"] == bool(d["differences"])
    assert "text_diff" not in d


def test_diff_two_refs_detects_close_time_and_threshold_differences(cli, venues):
    venues.poly_events = [poly_event([poly_market(
        rules="Resolves Yes if Bitcoin is above $90,000 on January 15, 2027 at noon UTC.",
        endDate="2027-01-15T12:00:00Z")])]
    d = cli("diff", K_REF, P_REF, "--json", expect=0).json()
    assert d["rules_differ"] is True
    assert d["differences"]
    for x in d["differences"]:
        assert {"code", "severity", "message"} <= set(x)


def test_diff_two_refs_same_market_no_differences(cli, synced):
    d = cli("diff", K_REF, K_REF, "--json", expect=0).json()
    assert d["rules_differ"] is False and d["differences"] == []
    assert "No material rule differences" in cli("diff", K_REF, K_REF, expect=0).output


def test_diff_two_refs_text_flag_json(cli, synced):
    d = cli("diff", K_REF, P_REF, "--text", "--json", expect=0).json()
    assert isinstance(d["text_diff"], list) and d["text_diff"]


def test_diff_two_refs_text_flag_human(cli, synced):
    r = cli("diff", K_REF, P_REF, "--text", expect=0)
    assert K_REF in r.output and P_REF in r.output


def test_diff_two_refs_works_without_sync_live(cli, venues):
    cli("diff", K_REF, P_REF, "--json", expect=0).json()


def test_diff_two_refs_second_missing(cli, synced):
    r = cli("diff", K_REF, "poly:ghost", "--json")
    assert r.exit_code == 1 and "error" in r.json()


def test_diff_live_flag(cli, synced):
    edit_kalshi(synced)
    cli("diff", K_REF, "--live", expect=0)
    # live fetch persisted the new version, so a plain diff now shows the change
    assert len(cli("diff", K_REF, "--json", expect=0).json()["diffs"]) == 1


# ------------------------------------------------------------------ watch


def test_watch_list_empty(cli):
    assert cli("watch", "list", "--json", expect=0).rows() == []
    assert "empty" in cli("watch", "list", expect=0).output.lower()


def test_watch_add_list_remove(cli, venues):
    assert cli("watch", "add", K_REF, P_REF, "--json", expect=0).json()["added"] == [K_REF, P_REF]
    assert cli("watch", "list", "--json", expect=0).rows() == [K_REF, P_REF] or set(cli("watch", "list", "--json").rows()) == {K_REF, P_REF}
    assert cli("status", "--json", expect=0).json()["watchlist"]
    assert cli("watch", "remove", K_REF, "--json", expect=0).json() == {"schema_version": 1, "removed": [K_REF]}
    assert cli("watch", "list", "--json", expect=0).rows() == [P_REF]


def test_watch_add_human_and_snapshots_market(cli, venues):
    assert "Watching" in cli("watch", "add", K_REF, expect=0).output
    assert cli("status", "--json", expect=0).json()["kalshi"] == 1


def test_watch_add_twice_is_idempotent(cli, venues):
    cli("watch", "add", K_REF, expect=0)
    cli("watch", "add", K_REF, expect=0)
    assert cli("watch", "list", "--json", expect=0).rows() == [K_REF]


def test_watch_add_404(cli, venues):
    r = cli("watch", "add", "kalshi:NOPE", "--json")
    assert r.exit_code != 0 and has_error(r.json())
    assert cli("watch", "list", "--json", expect=0).rows() == []


def test_watch_add_malformed_ref(cli, venues):
    r = cli("watch", "add", "bogus:x", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_watch_add_bad_payload(cli, venues):
    venues.overrides[f"{KALSHI}/markets/"] = {"market": {}}
    r = cli("watch", "add", K_REF, "--json")
    assert r.exit_code != 0 and has_error(r.json())


def test_watch_remove_not_watched(cli, venues):
    assert cli("watch", "remove", K_REF, "--json", expect=0).json() == {"schema_version": 1, "removed": []}
    assert "nothing" in cli("watch", "remove", K_REF, expect=0).output.lower()


def test_watch_remove_malformed_ref(cli):
    r = cli("watch", "remove", "bogus:x", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_watch_add_requires_ref(cli):
    assert cli("watch", "add").exit_code == 2


def test_watch_run_empty_watchlist(cli, venues):
    r = cli("watch", "run", "--once")
    assert r.exit_code == 1 and "empty" in r.output.lower()
    assert r.stdout.strip() == ""


def test_watch_run_once_no_change_emits_nothing(cli, venues):
    cli("watch", "add", K_REF, expect=0)
    r = cli("watch", "run", "--once", expect=0)
    assert r.stdout.strip() == ""


def test_watch_run_once_emits_rules_changed_jsonl(cli, venues):
    cli("watch", "add", K_REF, P_REF, expect=0)
    edit_kalshi(venues)
    r = cli("watch", "run", "--once", expect=0)
    events = r.jsonl()
    assert len(events) == 1
    e = events[0]
    assert e["event"] == "rules_changed" and e["ref"] == K_REF and e["at"] and e["schema_version"] == 1
    assert any("110,000" in l for l in e["diff"]) and isinstance(e["flags"], list)
    # and the change is recorded for `changes`
    assert cli("changes", "--json", expect=0).rows()[0]["ref"] == K_REF
    # a second poll with no new edit is silent
    assert cli("watch", "run", "--once", expect=0).stdout.strip() == ""


def test_watch_run_once_polymarket_change(cli, venues):
    cli("watch", "add", P_REF, expect=0)
    venues.poly_events = [poly_event([poly_market(rules=POLY_RULES + " Amended: ties resolve No.")])]
    events = cli("watch", "run", "--once", expect=0).jsonl()
    assert events[0]["event"] == "rules_changed" and events[0]["ref"] == P_REF


def test_watch_run_once_fetch_error_emits_error_event(cli, venues):
    cli("watch", "add", K_REF, P_REF, expect=0)
    venues.overrides[f"{KALSHI}/markets/"] = httpx.ReadTimeout("slow")
    events = cli("watch", "run", "--once", expect=0).jsonl()
    assert [e["event"] for e in events] == ["error"] and events[0]["ref"] == K_REF


def test_watch_run_once_http_status_error_event(cli, venues):
    cli("watch", "add", K_REF, expect=0)
    venues.overrides[f"{KALSHI}/markets/"] = venues._status_error(f"{KALSHI}/markets/x", 500)
    events = cli("watch", "run", "--once", expect=0).jsonl()
    assert events[0]["event"] == "error"


def test_watch_run_once_malformed_payload_does_not_crash(cli, venues):
    cli("watch", "add", K_REF, P_REF, expect=0)
    venues.overrides[f"{KALSHI}/markets/"] = {"market": {}}
    r = cli("watch", "run", "--once")
    assert r.exit_code in (0, 1)
    for e in r.jsonl():
        assert "event" in e


def test_watch_run_stdout_is_pure_jsonl(cli, venues):
    cli("watch", "add", K_REF, expect=0)
    edit_kalshi(venues)
    r = cli("watch", "run", "--once", expect=0)
    for line in r.stdout.splitlines():
        json.loads(line)


def test_watch_run_loop_stops_on_keyboard_interrupt(cli, venues, monkeypatch):
    cli("watch", "add", K_REF, expect=0)
    calls = []

    def interrupt(_self, timeout=None):
        calls.append(timeout)
        raise KeyboardInterrupt

    # The watch loop waits between rounds with threading.Event.wait (interruptible), not time.sleep.
    monkeypatch.setattr("threading.Event.wait", interrupt)
    r = cli("watch", "run", "--interval", "7")
    assert r.exit_code == 130  # Ctrl-C exits 130 in every command
    assert calls  # the loop reached a wait and the interrupt ended it cleanly


# ------------------------------------------------------------------ match


@pytest.fixture
def matched(cli, synced):
    d = cli("match", "run", "--json", expect=0).json()
    return d


def test_match_run_finds_obvious_pair(cli, synced):
    d = cli("match", "run", "--json", expect=0).json()
    assert d["candidates"] == 1
    top = d["top"][0]
    assert top["kalshi"]["ref"] == K_REF and top["poly"]["ref"] == P_REF
    assert top["status"] == "candidate" and 0.75 <= top["score"] <= 1.0
    assert top["match_id"].startswith("m_")


def test_match_run_human(cli, synced):
    r = cli("match", "run", expect=0)
    assert "candidate pairs" in r.output


def test_match_run_ignores_unrelated_markets(cli, venues):
    venues.poly_events = [poly_event([poly_market("fed-rate", question="Will the Fed cut rates in March 2027?",
                                                   description="Resolves Yes if the FOMC lowers rates at its March 2027 meeting.",
                                                   endDate="2027-03-20T00:00:00Z", groupItemTitle="Cut")], slug="fed")]
    cli("sync", expect=0)
    assert cli("match", "run", "--json", expect=0).json()["candidates"] == 0


def test_match_run_min_score_too_high(cli, synced):
    assert cli("match", "run", "--min-score", "1.0", "--json", expect=0).json()["candidates"] in (0, 1)


def test_match_run_min_score_out_of_range_is_clean(cli, synced):
    r = cli("match", "run", "--min-score", "1.5", "--json")
    j = r.json()  # either zero candidates or a clean JSON error; never a traceback
    assert (r.exit_code == 0 and j["candidates"] == 0) or (r.exit_code != 0 and has_error(j))


def test_match_run_query_and_category_filters(cli, synced):
    assert cli("match", "run", "--query", "bitcoin", "--json", expect=0).json()["candidates"] == 1
    assert cli("match", "run", "--category", "crypto", "--json", expect=0).json()["candidates"] == 1
    r = cli("match", "run", "--query", "zzzz", "--json")
    assert r.exit_code != 0 and "error" in r.json()


def test_match_run_idempotent_same_id(cli, synced):
    a = cli("match", "run", "--json", expect=0).json()["top"][0]["match_id"]
    b = cli("match", "run", "--json", expect=0).json()["top"][0]["match_id"]
    assert a == b
    assert len(cli("match", "list", "--json", expect=0).rows()) == 1


def test_match_run_non_numeric_option(cli, synced):
    assert cli("match", "run", "--min-score", "high").exit_code == 2


def test_match_list_json_and_human(cli, matched):
    rows = cli("match", "list", "--json", expect=0).rows()
    assert len(rows) == 1 and rows[0]["kalshi"]["ref"] == K_REF
    assert cli("match", "list", expect=0).output.strip()


def test_match_list_filters(cli, matched):
    assert len(cli("match", "list", "--status", "candidate", "--json", expect=0).rows()) == 1
    assert cli("match", "list", "--status", "confirmed", "--json", expect=0).rows() == []
    assert cli("match", "list", "--min-score", "1.0", "--json", expect=0).rows() in ([], cli("match", "list", "--json", expect=0).rows())
    rows = cli("match", "list", "--json", expect=0).rows()
    differ = cli("match", "list", "--differ-only", "--json", expect=0).rows()
    assert len(differ) == sum(1 for r in rows if r["rules_differ"])


def test_match_list_invalid_status(cli, matched):
    r = cli("match", "list", "--status", "bogus", "--json")
    # Either a clean error or an empty list is acceptable; a traceback is not.
    assert r.exit_code in (0, 1, 2)


def test_match_show(cli, matched):
    mid = matched["top"][0]["match_id"]
    d = cli("match", "show", mid, "--json", expect=0).json()
    assert d["match_id"] == mid and d["kalshi"]["ref"] == K_REF and d["poly"]["ref"] == P_REF
    assert isinstance(d["differences"], list) and d["rules_differ"] == bool(d["differences"])
    r = cli("match", "show", mid, expect=0)
    assert mid in r.output and "diff" in r.output


def test_match_show_unknown_id(cli, matched):
    r = cli("match", "show", "m_doesnotexist")
    assert r.exit_code == 1 and "no match" in r.output
    r = cli("match", "show", "m_doesnotexist", "--json")
    assert r.exit_code == 1 and "error" in r.json()


def test_match_confirm_and_reject(cli, matched):
    mid = matched["top"][0]["match_id"]
    assert cli("match", "confirm", mid, "--json", expect=0).json() == {"schema_version": 1, "match_id": mid, "status": "confirmed"}
    assert cli("match", "show", mid, "--json", expect=0).json()["status"] == "confirmed"
    assert cli("match", "reject", mid, "--json", expect=0).json()["status"] == "rejected"
    assert "rejected" in cli("match", "show", mid, expect=0).output
    assert "confirmed" in cli("match", "confirm", mid, expect=0).output


@pytest.mark.parametrize("cmd", ["confirm", "reject"])
def test_match_label_unknown_id(cli, matched, cmd):
    r = cli("match", cmd, "m_nope")
    assert r.exit_code == 1 and "no match" in r.output
    r = cli("match", cmd, "m_nope", "--json")
    assert r.exit_code == 1 and "error" in r.json()


def test_match_labels_survive_rerun(cli, matched):
    mid = matched["top"][0]["match_id"]
    cli("match", "confirm", mid, expect=0)
    cli("match", "run", expect=0)
    assert cli("match", "show", mid, "--json", expect=0).json()["status"] == "confirmed"


def test_match_export_stdout_includes_pair(cli, matched):
    d = cli("match", "export", expect=0).json()
    assert d["clause_version"] and d["generated_at"]
    assert [m["match_id"] for m in d["matches"]] == [matched["top"][0]["match_id"]]
    assert d["matches"][0]["kalshi"]["ref"] == K_REF and d["matches"][0]["poly"]["ref"] == P_REF


def test_match_export_excludes_rejected_by_default(cli, matched):
    mid = matched["top"][0]["match_id"]
    cli("match", "reject", mid, expect=0)
    assert cli("match", "export", expect=0).json()["matches"] == []
    assert len(cli("match", "export", "--status", "rejected", expect=0).json()["matches"]) == 1


def test_match_export_status_filter(cli, matched):
    mid = matched["top"][0]["match_id"]
    assert cli("match", "export", "--status", "confirmed", expect=0).json()["matches"] == []
    cli("match", "confirm", mid, expect=0)
    assert len(cli("match", "export", "--status", "confirmed", expect=0).json()["matches"]) == 1


def test_match_export_out_file(cli, matched, tmp_path):
    f = tmp_path / "pairs.json"
    r = cli("match", "export", "--out", f, expect=0)
    assert r.stdout.strip() == ""  # nothing on stdout when writing to a file
    d = json.loads(f.read_text())
    assert len(d["matches"]) == 1


def test_match_export_out_unwritable_path_is_clean(cli, matched, tmp_path):
    r = cli("match", "export", "--out", tmp_path / "no" / "such" / "dir" / "x.json")
    assert r.exit_code != 0 and "error" in r.output.lower()


def test_match_export_out_is_directory(cli, matched, tmp_path):
    r = cli("match", "export", "--out", tmp_path)
    assert r.exit_code != 0


def test_match_export_invalid_status(cli, matched):
    r = cli("match", "export", "--status", "bogus")
    assert r.exit_code in (0, 1, 2)


def test_match_view_survives_missing_market_rows(cli, matched, db):
    import sqlite3
    c = sqlite3.connect(db)
    tables = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
    assert "markets" in tables
    c.execute("delete from markets where ref=?", (K_REF,))
    c.commit()
    c.close()
    mid = matched["top"][0]["match_id"]
    cli("match", "show", mid, "--json", expect=0).json()
    cli("match", "list", expect=0)
    cli("match", "export", expect=0).json()


# ------------------------------------------------------------------ DB robustness


def test_corrupt_db_file_is_clean_error(cli, db):
    db.write_bytes(b"this is not a sqlite database at all" * 100)
    r = cli("status", "--json")
    assert r.exit_code != 0


def test_status_counts_rule_changes_and_matches(cli, synced):
    edit_kalshi(synced)
    cli("sync", expect=0)
    cli("match", "run", expect=0)
    d = cli("status", "--json", expect=0).json()
    assert d["changes"] == 1 and d["matches"] == 1


# ------------------------------------------------------------------ global: nothing ever prints a traceback


@pytest.mark.parametrize(
    "args",
    [
        ["rules"], ["diff"], ["search"], ["match", "show"], ["match", "confirm"], ["watch", "remove"],
        ["nonexistent-command"], ["sync", "--bogus-flag"], ["changes", "--limit", "x"], ["flags", "--limit", "-1"],
        ["search", "x", "--limit", "-5"], ["search", "x", "--limit", "0"], ["changes", "--limit", "0"],
    ],
)
def test_bad_usage_never_traceback(cli, args):
    cli(*args)  # fixture asserts no traceback / no uncaught exception
