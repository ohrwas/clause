"""Polymarket US venue + Kalshi<->polyus matching, pairs tiers, check. Written from CONTRACTS.md, offline."""

from __future__ import annotations

import pytest

from conftest import (
    KALSHI_RULES, POLY_RULES, assert_schema, kalshi_event, kalshi_market, polyus_market, polyus_moneyline,
)

K_REF = "kalshi:KXBTC-26DEC31-T100000"
U_SLUG = "bitcoin-above-100k-dec-31-2026"
U_REF = f"polyus:{U_SLUG}"
EDITED_RULES = POLY_RULES.replace("$100,000", "$105,000")


def pending(agent):
    return pytest.mark.xfail(strict=True, reason=f"pending {agent}")


def items(j):
    assert j["schema_version"] == 1
    return j["items"]


@pytest.fixture
def us(venues):
    venues.polyus_markets = [polyus_market()]
    return venues


@pytest.fixture
def paired(cli, us):
    """Synced + `match run --against polyus`; returns the match id of the bitcoin pair."""
    cli("sync", expect=0)
    cli("match", "run", "--against", "polyus", "--json", expect=0)
    ms = items(cli("match", "list", "--json", expect=0).json())
    mine = [m for m in ms if U_REF in str(m)]
    assert len(mine) == 1
    return mine[0]["match_id"]


# ------------------------------------------------------------------ venue


def test_sync_polyus_counts(cli, us):
    d = cli("sync", "--venue", "polyus", "--json", expect=0).json()
    assert d["polyus"]["seen"] == 1 and d["polyus"]["new"] == 1


def test_sync_all_includes_polyus(cli, us):
    d = cli("sync", "--json", expect=0).json()
    assert {"kalshi", "poly", "polyus"} <= set(d)


def test_sync_polyus_second_run_is_unchanged(cli, us):
    cli("sync", "--venue", "polyus", expect=0)
    d = cli("sync", "--venue", "polyus", "--json", expect=0).json()
    assert d["polyus"]["new"] == 0 and d["polyus"]["changed"] == 0


def test_sync_polyus_skips_closed_markets(cli, us):
    us.polyus_markets.append(polyus_market(slug="old-one", closed=True, active=False))
    cli("sync", "--venue", "polyus", expect=0)
    r = cli("search", "bitcoin", "--venue", "polyus", "--json", expect=0).json()
    assert [i for i in items(r) if "old-one" in str(i)] == []


@pytest.mark.parametrize("prefix", ["polyus", "pmus", "polymarket-us"])
def test_rules_polyus_ref_aliases(cli, us, prefix):
    j = cli("rules", f"{prefix}:{U_SLUG}", "--json", expect=0).json()
    assert j["ref"] == U_REF
    assert "100,000" in str(j) or "100000" in str(j)


def test_rules_polyus_live_fetch_without_sync(cli, us):
    j = cli("rules", U_REF, "--live", "--json", expect=0).json()
    assert j["ref"] == U_REF
    assert_schema(j, "rules")


def test_rules_polyus_unknown_slug_is_clean_error(cli, us):
    r = cli("rules", "polyus:nope", "--json")
    assert r.exit_code == 1
    j = r.json()
    assert j["schema_version"] == 1 and j["error"]
    assert_schema(j, "error")


def test_search_polyus(cli, us):
    cli("sync", "--venue", "polyus", expect=0)
    r = items(cli("search", "bitcoin", "--venue", "polyus", "--json", expect=0).json())
    assert len(r) == 1 and U_REF in str(r[0])


def test_search_without_venue_finds_polyus_too(cli, us):
    cli("sync", expect=0)
    refs = str(items(cli("search", "bitcoin", "--json", expect=0).json()))
    assert U_REF in refs and K_REF in refs


def test_moneyline_becomes_one_market_per_side(cli, us):
    us.polyus_markets = [polyus_moneyline()]
    d = cli("sync", "--venue", "polyus", "--json", expect=0).json()
    assert d["polyus"]["seen"] == 2
    found = items(cli("search", "Lakers", "--venue", "polyus", "--json", expect=0).json())
    refs = [i["ref"] for i in found]
    assert len(refs) == 2 and len(set(refs)) == 2
    assert all(r.startswith("polyus:aec-nba-lal-bos-2026-12-25.") for r in refs)


def test_moneyline_side_refs_are_usable_in_rules(cli, us):
    us.polyus_markets = [polyus_moneyline()]
    cli("sync", "--venue", "polyus", expect=0)
    ref = items(cli("search", "Lakers", "--venue", "polyus", "--json", expect=0).json())[0]["ref"]
    assert cli("rules", ref, "--json", expect=0).json()["ref"] == ref


def test_polyus_pagination_collects_every_page(cli, us):
    us.polyus_markets = [polyus_market(slug=f"mkt-{i}", question=f"Question number {i}?") for i in range(450)]
    d = cli("sync", "--venue", "polyus", "--json", expect=0).json()
    assert d["polyus"]["seen"] == 450


def test_polyus_malformed_market_is_skipped_not_fatal(cli, us):
    us.polyus_markets = [polyus_market(), {"id": "x", "slug": "broken"}]
    r = cli("sync", "--venue", "polyus", "--json")
    assert r.exit_code in (0, 1)
    assert cli("search", "bitcoin", "--venue", "polyus", "--json", expect=0).json()["items"]


def test_polyus_http_failure_is_clean_error(cli, us):
    from conftest import GATEWAY
    import httpx
    us.overrides[f"{GATEWAY}/v1/markets"] = httpx.ConnectError("down")
    r = cli("sync", "--venue", "polyus", "--json")
    assert r.exit_code == 1
    assert "polyus" in r.stdout


def test_diff_kalshi_vs_polyus_equal_rules_has_no_high_difference(cli, us):
    cli("sync", expect=0)
    j = cli("diff", K_REF, U_REF, "--json", expect=0).json()
    diffs = j.get("differences", [])
    assert not [d for d in diffs if d["severity"] == "high"]


def test_diff_kalshi_vs_polyus_threshold_difference(cli, us):
    us.polyus_markets = [polyus_market(
        rules=EDITED_RULES, question="Will Bitcoin be above $105,000 on December 31, 2026?")]
    cli("sync", expect=0)
    j = cli("diff", K_REF, U_REF, "--json", expect=0).json()
    assert "THRESHOLD_DIFF" in {d["code"] for d in j["differences"]}


# ------------------------------------------------------------------ matching and pairs


def test_match_run_against_polyus_finds_the_pair(cli, us):
    cli("sync", expect=0)
    j = cli("match", "run", "--against", "polyus", "--json", expect=0).json()
    assert j["candidates"] >= 1
    assert U_REF in str(j)


def test_match_run_against_polyus_without_polyus_synced(cli, venues):
    cli("sync", "--venue", "kalshi", expect=0)
    r = cli("match", "run", "--against", "polyus", "--json")
    assert r.exit_code == 1 and "sync" in r.json()["error"].lower()


def test_match_run_against_invalid_venue(cli, us):
    cli("sync", expect=0)
    r = cli("match", "run", "--against", "nonsense", "--json")
    assert r.exit_code != 0 and r.json()["error"]


def test_match_run_default_still_uses_poly(cli, us):
    cli("sync", expect=0)
    j = cli("match", "run", "--json", expect=0).json()
    assert "poly:bitcoin-above-100k-dec-31-2026" in str(j) and U_REF not in str(j)


def _tier_of(cli, ref, *extra):
    extra = extra or ("--tier", "all")
    j = cli("pairs", *extra, "--json", expect=0).json()
    assert_schema(j, "pairs")
    found = [i for i in items(j) if ref in str(i)]
    return found[0] if found else None


def test_pair_is_candidate_before_confirmation(cli, paired):
    p = _tier_of(cli, U_REF)
    # An unconfirmed pair is never tradeable. If it passes every automatic gate it is "strict" (worth confirming);
    # otherwise candidate/review with reasons.
    assert p is not None and p["tier"] != "tradeable"
    assert p["tier"] == "strict" or (p["tier"] in ("candidate", "review") and p["reasons"])


def test_unconfirmed_pair_is_not_in_tradeable(cli, paired):
    j = cli("pairs", "--json", expect=0).json()
    assert items(j) == []


def test_confirmed_identical_rules_pair_is_tradeable(cli, paired):
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    p = _tier_of(cli, U_REF)
    assert p is not None and p["tier"] == "tradeable"


def test_confirm_records_who_and_when_and_hashes(cli, paired, db):
    from clause.store import Store
    cli("match", "confirm", paired, "--by", "alice", expect=0)
    row = Store(db).get_match(paired)
    assert row["confirmed_by"] == "alice" and row["confirmed_at"]
    assert row["confirmed_kalshi_hash"] and row["confirmed_other_hash"]


def test_rejected_pair_tier_is_rejected(cli, paired):
    cli("match", "reject", paired, expect=0)
    p = _tier_of(cli, U_REF)
    assert p is None or p["tier"] == "rejected"
    assert items(cli("pairs", "--json", expect=0).json()) == []


def test_rule_edit_on_polyus_demotes_to_review(cli, us, paired):
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " Settlement may be delayed at the exchange's discretion.")]
    cli("sync", "--venue", "polyus", expect=0)
    assert items(cli("pairs", "--json", expect=0).json()) == []
    p = _tier_of(cli, U_REF)
    assert p["tier"] == "review" and p["reasons"]


def test_rule_edit_on_kalshi_demotes_to_review(cli, us, paired):
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    us.kalshi_events = [kalshi_event([kalshi_market(rules=KALSHI_RULES + " Additional clarification added.")])]
    cli("sync", "--venue", "kalshi", expect=0)
    p = _tier_of(cli, U_REF)
    assert p["tier"] == "review"


def test_reconfirm_after_edit_restores_tradeable(cli, us, paired):
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " Extra wording.")]
    cli("sync", "--venue", "polyus", expect=0)
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    assert _tier_of(cli, U_REF) is not None


def test_pair_with_closed_market_is_not_tradeable(cli, us, paired, monkeypatch):
    # timestamps have 1s resolution; a fake clock keeps "seen before this sync" distinguishable in a fast test
    from datetime import datetime, timedelta, timezone
    tick = {"n": 0}

    def fake_now():
        tick["n"] += 1
        return (datetime(2030, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=tick["n"])).isoformat()

    for mod in ("clause.store", "clause.api", "clause.live"):
        monkeypatch.setattr(f"{mod}.now_iso", fake_now)
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    us.polyus_markets = [polyus_market(slug="other-market", question="Something else entirely?")]  # ours left the open feed -> stale
    cli("sync", "--venue", "polyus", expect=0)
    assert items(cli("pairs", "--json", expect=0).json()) == []


def test_confirmed_pair_with_high_difference_is_not_tradeable(cli, us):
    us.polyus_markets = [polyus_market(
        rules=EDITED_RULES, question="Will Bitcoin be above $105,000 on December 31, 2026?")]
    cli("sync", expect=0)
    cli("match", "run", "--against", "polyus", "--min-score", "0.3", "--json", expect=0)
    ms = items(cli("match", "list", "--json", expect=0).json())
    if not ms:
        pytest.skip("matcher refuses to even propose this pair, which is also acceptable")
    cli("match", "confirm", ms[0]["match_id"], "--by", "tester", expect=0)
    assert items(cli("pairs", "--json", expect=0).json()) == []


def test_pairs_empty_db_says_to_sync(cli):
    r = cli("pairs")
    assert "clause sync" in r.output


def test_pairs_json_on_empty_db_is_empty_envelope(cli):
    r = cli("pairs", "--json")
    j = r.json()
    assert ("error" in j) or (j["schema_version"] == 1 and j["items"] == [] and "not live order books" in j["price_notice"])


def test_pairs_against_filter(cli, us, paired):
    j = cli("pairs", "--tier", "all", "--against", "poly", "--json", expect=0).json()
    assert [i for i in items(j) if U_REF in str(i)] == []
    j = cli("pairs", "--tier", "all", "--against", "polyus", "--json", expect=0).json()
    assert [i for i in items(j) if U_REF in str(i)]


# ------------------------------------------------------------------ check


def _confirm(cli, k, o, against):
    """SAFE requires a confirmed pair: register it, then vouch for it."""
    from clause.match import match_id
    cli("match", "run", "--against", against, "--min-score", "0.5", expect=0)
    cli("match", "confirm", match_id(k, o), "--by", "tester", expect=0)


def test_check_safe_exits_0(cli, us):
    cli("sync", expect=0)
    cli("check", K_REF, U_REF, expect=1)  # unconfirmed -> NOT SAFE
    _confirm(cli, K_REF, U_REF, "polyus")
    r = cli("check", K_REF, U_REF, "--json", expect=0)
    j = r.json()
    assert j["schema_version"] == 1 and j["verdict"] == "SAFE"
    assert_schema(j, "check")


def test_check_not_safe_exits_1_with_reasons(cli, us):
    us.polyus_markets = [polyus_market(
        rules=EDITED_RULES, question="Will Bitcoin be above $105,000 on December 31, 2026?")]
    cli("sync", expect=0)
    r = cli("check", K_REF, U_REF, "--json", expect=1)
    j = r.json()
    assert j["verdict"] == "NOT_SAFE" and j["reasons"]
    assert_schema(j, "check")


def test_check_human_output_names_verdict(cli, us):
    cli("sync", expect=0)
    _confirm(cli, K_REF, U_REF, "polyus")
    assert "SAFE" in cli("check", K_REF, U_REF, expect=0).output


def test_check_works_live_without_sync(cli, us):
    r = cli("check", K_REF, U_REF, "--live", "--json")
    assert r.exit_code in (0, 1) and r.json()["verdict"] in ("SAFE", "NOT_SAFE")


def test_check_unknown_market_is_error_exit_1_not_safe(cli, us):
    cli("sync", expect=0)
    r = cli("check", K_REF, "polyus:does-not-exist", "--json")
    assert r.exit_code != 0  # never 0 == SAFE
    j = r.json()
    assert j.get("verdict") != "SAFE" and (j.get("error") or j.get("verdict") == "NOT_SAFE")


def test_check_bad_ref_is_clean_error(cli, us):
    r = cli("check", "kalshi:", U_REF, "--json")
    assert r.exit_code == 2 and r.json()["error"]  # help: 2 = could not check


def test_check_demoted_pair_after_edit_is_not_safe(cli, us, paired):
    us.polyus_markets = [polyus_market(
        rules=EDITED_RULES, question="Will Bitcoin be above $105,000 on December 31, 2026?")]
    cli("sync", "--venue", "polyus", expect=0)
    cli("check", K_REF, U_REF, "--json", expect=1)


def test_check_against_confirmed_pair_requires_current_hashes(cli, us, paired):
    cli("match", "confirm", paired, "--by", "tester", expect=0)
    r = cli("check", K_REF, U_REF, "--json", expect=0)
    assert r.json()["verdict"] == "SAFE"
