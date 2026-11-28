"""Precision of the match scorer on hand-labelled real Kalshi <-> Polymarket pairs.

tests/fixtures/match_labels.jsonl holds 374 pairs sampled from a real snapshot (stratified by score band, both
venues' rules read by hand). label: yes = same contract, related = same event but different threshold/bin/comparator,
no = a different contract. text_sim is the corpus-level TF-IDF cosine at labelling time; the pair-level checks
(dates, numbers, contract type, side, place) are recomputed here, so the test needs no database.
splits: design (used to build the checks), holdout and holdout2 (labelled on later runs, then partly used for tuning),
fresh1/fresh2/fresh3/fresh4 (drawn from a newer real snapshot; fresh1 was measured BEFORE any tuning: 0.54 / 0.90 / 0.94 / 0.92
strict precision in the 0.75-0.80 / 0.80-0.85 / 0.85-0.90 / 0.90+ bands, 0.825 overall; fresh2, fresh3 and fresh4 were each measured
on the scorer as it stood, 0.958, 0.94 and 0.97 overall, and their errors were then fixed, so the figures asserted here are
post-fix) and polyus (tests/fixtures/match_labels_polyus.jsonl: Kalshi vs Polymarket US, labelled from titles, outcomes and
ids; also post-fix).
label "yes" = same question and threshold. A different resolution source is still "yes": SOURCE_DIFF reports it and the
strict tier excludes it. "above 70" vs "70 or more" is "related": the contracts differ at 70 itself.
"""

import json
from pathlib import Path

import pytest

from clause.diff import compare
from clause.match import auto_tier, classify, pair_score

MIN_SCORE = 0.75
FIX = Path(__file__).parent / "fixtures"
INTL = [json.loads(line) for line in (FIX / "match_labels.jsonl").read_text().splitlines()]
POLYUS = [json.loads(line) for line in (FIX / "match_labels_polyus.jsonl").read_text().splitlines()]
ROWS = INTL + POLYUS


def _score(r):
    return pair_score(r["k"], r["p"], r["text_sim"])


def _kept(rows):
    return [r for r in rows if _score(r) >= MIN_SCORE]


def _precision(rows, strict=True):
    kept = _kept(rows)
    good = sum(r["label"] == "yes" or (not strict and r["label"] == "related") for r in kept)
    return good / len(kept)


def test_fixture_is_big_and_mixed():
    assert len(ROWS) >= 600
    assert {r["label"] for r in ROWS} == {"yes", "related", "no"}
    assert {"design", "holdout", "holdout2", "fresh1", "fresh2", "fresh3", "fresh4", "polyus"} <= {r["split"] for r in ROWS}


def test_overall_precision_at_default_threshold():
    # measured 0.998 strict on everything (post-fix); an untouched draw (fresh1) was 0.825 before the fixes
    assert _precision(ROWS) >= 0.99
    assert _precision(ROWS, strict=False) >= 0.995


@pytest.mark.parametrize("split", ["design", "holdout", "holdout2", "fresh1", "fresh2", "fresh3", "fresh4", "polyus"])
def test_precision_per_split(split):
    assert _precision([r for r in ROWS if r["split"] == split]) >= 0.97


def test_polyus_pairs_are_precise_and_present():
    assert len(POLYUS) >= 150
    assert {r["label"] for r in POLYUS} >= {"yes", "no"}
    assert _precision(POLYUS) >= 0.99
    # a spread on the other team, a quarter/half spread and a map winner vs the series winner stay out
    wrong = [r for r in POLYUS if r["label"] == "no"]
    assert sum(_score(r) < MIN_SCORE for r in wrong) / len(wrong) >= 0.95


@pytest.mark.parametrize("lo,hi,floor", [(0.75, 0.80, 0.97), (0.80, 0.85, 0.98), (0.85, 0.90, 0.98), (0.90, 2.0, 0.98)])
def test_precision_per_score_band(lo, hi, floor):
    band = [r for r in ROWS if lo <= _score(r) < hi]
    assert len(band) >= 20
    assert sum(r["label"] == "yes" for r in band) / len(band) >= floor


def test_recall_of_true_pairs_is_kept():
    yes = [r for r in ROWS if r["label"] == "yes"]
    # pairs below 0.75 in the sample were already below it from text similarity alone, so recall here is a floor
    assert sum(_score(r) >= MIN_SCORE for r in yes) / len(yes) >= 0.90


def test_known_wrong_pairs_are_rejected():
    wrong = [r for r in ROWS if r["label"] == "no" and r["note"]]
    assert len(wrong) >= 25
    assert sum(_score(r) < MIN_SCORE for r in wrong) / len(wrong) >= 0.95


def test_reported_differences_match_labels():
    for r in ROWS:
        codes = {d["code"] for d in compare(r["k"], r["p"])}
        for c in r["expect_diffs"]:
            assert c in codes, (r["id"], c, r["note"])
        for c in r["forbid_diffs"]:
            assert c not in codes, (r["id"], c)


# ---------------------------------------------------------------- strict automatic tier
def _auto(r):
    return auto_tier({"score": _score(r)}, r["k"], r["p"], compare(r["k"], r["p"]))["tier"] == "strict"


def test_strict_tier_is_100_percent_correct_and_not_tiny():
    strict = [r for r in ROWS if _auto(r)]
    wrong = [(r["id"], r["label"], r["note"]) for r in strict if r["label"] != "yes"]
    assert not wrong, wrong
    assert len(strict) >= 450  # measured 491 of 944 labelled "yes" pairs; Wilson 95% lower bound 0.9915
    assert any(r["split"] == "polyus" for r in strict)


def test_strict_tier_excludes_what_a_trader_must_look_at():
    labelled_yes_with_source_diff = [r for r in ROWS if r["label"] == "yes" and "src differs" in r["note"]]
    assert labelled_yes_with_source_diff and not any(_auto(r) for r in labelled_yes_with_source_diff)


# ---------------------------------------------------------------- classify
def _pair():
    r = next(x for x in POLYUS if x["label"] == "yes" and _auto(x))
    k = dict(r["k"], status="active", rules_hash="hk")
    o = dict(r["p"], status="active", rules_hash="ho")
    return r, k, o, compare(r["k"], r["p"])


def _row(r, **kw):
    return {"score": _score(r), "status": "confirmed", "confirmed_kalshi_hash": "hk", "confirmed_other_hash": "ho", **kw}


def test_classify_tradeable_needs_confirmation_hashes_and_open_markets():
    r, k, o, d = _pair()
    assert classify(_row(r), k, o, d)["tier"] == "tradeable"
    assert classify(_row(r, status="candidate"), k, o, d)["tier"] == "review"  # passes the gates, awaits a person
    assert classify(_row(r, status="rejected"), k, o, d)["tier"] == "rejected"
    assert classify(_row(r), dict(k, status="closed"), o, d)["tier"] == "review"
    assert classify(_row(r), k, dict(o, status="stale"), d)["tier"] == "review"
    assert classify(_row(r, score=0.5), k, o, d)["tier"] == "review"


def test_classify_rules_change_demotes_to_review():
    r, k, o, d = _pair()
    out = classify(_row(r), dict(k, rules_hash="changed"), o, d)
    assert out["tier"] == "review" and any("kalshi rules changed" in x for x in out["reasons"])
    out = classify(_row(r), k, dict(o, rules_hash="changed"), d)
    assert out["tier"] == "review" and any("other-venue rules changed" in x for x in out["reasons"])


def test_classify_null_confirmation_hashes_are_never_tradeable():
    r, k, o, d = _pair()
    out = classify(_row(r, confirmed_kalshi_hash=None, confirmed_other_hash=None), k, o, d)
    assert out == {"tier": "review", "reasons": ["re-confirm: no rules snapshot"]}


def test_classify_high_or_medium_difference_is_never_tradeable():
    r, k, o, d = _pair()
    bad = d + [{"code": "THRESHOLD_DIFF", "severity": "high", "message": "x", "a": None, "b": None}]
    assert classify(_row(r), k, o, bad)["tier"] == "review"
    bad = d + [{"code": "SOURCE_DIFF", "severity": "medium", "message": "x", "a": None, "b": None}]
    assert classify(_row(r), k, o, bad)["tier"] == "review"
    assert classify(_row(r, status="candidate"), k, o, bad)["tier"] == "candidate"
