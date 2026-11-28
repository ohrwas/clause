"""Precision of the match scorer on hand-labelled real Kalshi <-> Polymarket pairs.

tests/fixtures/match_labels.jsonl holds 374 pairs sampled from a real snapshot (stratified by score band, both
venues' rules read by hand). label: yes = same contract, related = same event but different threshold/bin/comparator,
no = a different contract. text_sim is the corpus-level TF-IDF cosine at labelling time; the pair-level checks
(dates, numbers, contract type, side, place) are recomputed here, so the test needs no database.
splits: design (used to build the checks), holdout and holdout2 (labelled on later runs, then partly used for tuning).
"""

import json
from pathlib import Path

import pytest

from clause.diff import compare
from clause.match import pair_score

MIN_SCORE = 0.75
ROWS = [json.loads(line) for line in (Path(__file__).parent / "fixtures" / "match_labels.jsonl").read_text().splitlines()]


def _score(r):
    return pair_score(r["k"], r["p"], r["text_sim"])


def _kept(rows):
    return [r for r in rows if _score(r) >= MIN_SCORE]


def _precision(rows, strict=True):
    kept = _kept(rows)
    good = sum(r["label"] == "yes" or (not strict and r["label"] == "related") for r in kept)
    return good / len(kept)


def test_fixture_is_big_and_mixed():
    assert len(ROWS) >= 150
    assert {r["label"] for r in ROWS} == {"yes", "related", "no"}
    assert {"design", "holdout", "holdout2"} <= {r["split"] for r in ROWS}


def test_overall_precision_at_default_threshold():
    # measured 0.958 strict (0.997 counting same-event-different-threshold); the old scorer got 0.75 on the same pairs
    assert _precision(ROWS) >= 0.94
    assert _precision(ROWS, strict=False) >= 0.98


@pytest.mark.parametrize("split", ["design", "holdout", "holdout2"])
def test_precision_per_split(split):
    assert _precision([r for r in ROWS if r["split"] == split]) >= 0.92


@pytest.mark.parametrize("lo,hi,floor", [(0.75, 0.80, 0.72), (0.80, 0.85, 0.92), (0.85, 0.90, 0.92), (0.90, 2.0, 0.96)])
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
