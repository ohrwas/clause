"""Sharing confirmations (match export -> match import) and the opt-in CLAUSE_TRUST_STRICT mode."""

import json

from conftest import POLY_RULES, poly_event, poly_market

from clause import Clause
from clause.match import match_id

K_REF = "kalshi:KXBTC-26DEC31-T100000"
P_REF = "poly:bitcoin-above-100k-dec-31-2026"
MID = match_id(K_REF, P_REF)


def confirmed_export(cli, tmp_path):
    cli("sync", expect=0)
    cli("match", "run", "--min-score", "0.5", expect=0)
    cli("match", "confirm", MID, "--by", "alice", expect=0)
    out = tmp_path / "registry.json"
    cli("match", "export", "--status", "confirmed", "--out", out, expect=0)
    return out


def fresh_db(tmp_path, monkeypatch, name="other.db"):
    monkeypatch.setenv("CLAUSE_DB", str(tmp_path / name))


def test_export_carries_the_confirmation_snapshot(cli, venues, tmp_path):
    entry = json.loads(confirmed_export(cli, tmp_path).read_text())["matches"][0]
    assert entry["confirmed_by"] == "alice" and entry["confirmed_kalshi_hash"] and entry["confirmed_other_hash"]


def test_import_into_an_empty_db_needs_no_sync(cli, venues, tmp_path, monkeypatch):
    reg = confirmed_export(cli, tmp_path)
    fresh_db(tmp_path, monkeypatch)
    r = cli("match", "import", reg, "--json", expect=0).json()
    assert r["imported"] == 1 and r["match_ids"] == [MID] and r["skipped"] == []
    assert cli("check", K_REF, P_REF, expect=0)  # SAFE right away on the new machine
    assert Clause().pairs()["items"][0]["match_id"] == MID


def test_import_skips_pairs_whose_rules_changed_since_confirmation(cli, venues, tmp_path, monkeypatch):
    reg = confirmed_export(cli, tmp_path)
    venues.poly_events = [poly_event([poly_market(description=POLY_RULES + " Clarification (Dec 1): a late edit.")])]
    fresh_db(tmp_path, monkeypatch)
    r = cli("match", "import", reg, "--json", expect=0).json()
    assert r["imported"] == 0 and "rules changed" in r["skipped"][0]["reason"]
    assert Clause().pairs()["items"] == []


def test_import_is_idempotent_and_rejects_non_registries(cli, venues, tmp_path, monkeypatch):
    reg = confirmed_export(cli, tmp_path)
    assert cli("match", "import", reg, "--json", expect=0).json()["imported"] == 1
    assert cli("match", "import", reg, "--json", expect=0).json()["imported"] == 1  # same pair, still one row
    assert len(Clause().pairs()["items"]) == 1
    bad = tmp_path / "bad.json"
    bad.write_text('{"nope": 1}')
    assert "not a clause registry" in cli("match", "import", bad, "--json").json()["error"]
    assert cli("match", "import", tmp_path / "missing.json").exit_code == 1


def test_trust_strict_is_off_by_default(cli, venues, monkeypatch):
    monkeypatch.delenv("CLAUSE_TRUST_STRICT", raising=False)
    cli("sync", expect=0)
    assert Clause().check(K_REF, P_REF)["verdict"] == "NOT_SAFE"
    assert Clause().pairs()["items"] == []


def test_trust_strict_opt_in_counts_strict_matches_as_tradeable(cli, venues, monkeypatch):
    monkeypatch.setenv("CLAUSE_TRUST_STRICT", "1")
    cli("sync", expect=0)
    cli("match", "run", "--min-score", "0.5", expect=0)
    r = Clause().check(K_REF, P_REF)
    assert r["verdict"] == "SAFE" and any("CLAUSE_TRUST_STRICT" in n for n in r["notes"])
    items = Clause().pairs()["items"]
    assert items and items[0]["tier"] == "tradeable" and items[0]["trusted"] is True


def test_trust_strict_never_overrides_a_real_difference(cli, venues, monkeypatch):
    monkeypatch.setenv("CLAUSE_TRUST_STRICT", "1")
    venues.poly_events = [poly_event([poly_market(question="Will Bitcoin be above $150,000 on December 31, 2026?",
                                                  description=POLY_RULES.replace("$100,000", "$150,000"))])]
    cli("sync", expect=0)
    assert Clause().check(K_REF, P_REF)["verdict"] == "NOT_SAFE"
