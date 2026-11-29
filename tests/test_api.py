"""Python API, JSON schema, `check`/`pairs`, MCP server and `connect`. Network is faked (see conftest.py)."""

from __future__ import annotations

import json

import httpx
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator

import clause
from clause import Clause, ClauseError
from clause import api as api_mod
from conftest import (
    KALSHI_RULES, kalshi_event, kalshi_market, poly_event, poly_market, POLY_RULES,
)

K_REF = "kalshi:KXBTC-26DEC31-T100000"
P_REF = "poly:bitcoin-above-100k-dec-31-2026"

CMD = api_mod.clause_command()
SCHEMA = json.loads((__import__("pathlib").Path(clause.__file__).parent / "schema.json").read_text())


def validate(obj, name):
    Draft202012Validator({"$ref": f"#/$defs/{name}", "$defs": SCHEMA["$defs"]}).validate(obj)


@pytest.fixture
def c(db, venues):
    cl = Clause()
    cl.sync()
    return cl


def _confirm(cli, k, o, against):
    """SAFE requires a confirmed pair: register it, then vouch for it."""
    from clause.match import match_id
    cli("match", "run", "--against", against, "--min-score", "0.5", expect=0)
    cli("match", "confirm", match_id(k, o), "--by", "tester", expect=0)


def confirm_pair(cli, by="tester"):
    cli("match", "run", "--min-score", "0.5", expect=0)
    mid = cli("match", "list", "--json", expect=0).json()["items"][0]["match_id"]
    cli("match", "confirm", mid, "--by", by, expect=0)
    return mid


# ------------------------------------------------------------------ schema / envelope


def test_schema_version_constant():
    assert clause.SCHEMA_VERSION == 1
    Draft202012Validator.check_schema(SCHEMA)


def test_list_outputs_are_wrapped_and_versioned(cli, synced):
    for args in (["search", "bitcoin"], ["flags", "--min-score", "0"], ["changes"], ["match", "list"], ["watch", "list"]):
        j = cli(*args, "--json", expect=0).json()
        assert j["schema_version"] == 1 and isinstance(j["items"], list), args


def test_object_outputs_are_versioned(cli, synced):
    assert cli("status", "--json", expect=0).json()["schema_version"] == 1
    j = cli("rules", K_REF, "--json", expect=0).json()
    validate(j, "rules")
    assert cli("sync", "--json", expect=0).json()["schema_version"] == 1


def test_errors_are_versioned(cli):
    j = cli("rules", "kalshi:", "--json", expect=1).json()
    validate(j, "error")
    assert j["schema_version"] == 1 and j["error"]


def test_watch_events_are_versioned(cli, synced):
    cli("watch", "add", K_REF, expect=0)
    synced.kalshi_events = [kalshi_event([kalshi_market(rules_primary=KALSHI_RULES + " New clause.")])]
    ev = cli("watch", "run", "--once", expect=0).jsonl()
    assert ev and all(e["schema_version"] == 1 and e["at"] for e in ev)
    for e in ev:
        validate(e, "event")


# ------------------------------------------------------------------ python API


def test_api_matches_cli_json(c, cli):
    assert c.rules(K_REF) == cli("rules", K_REF, "--json", expect=0).json()
    assert c.search("bitcoin") == cli("search", "bitcoin", "--json", expect=0).json()
    assert c.changes() == cli("changes", "--json", expect=0).json()
    assert c.compare(K_REF, P_REF) == cli("diff", K_REF, P_REF, "--json", expect=0).json()


def test_api_errors_raise_clause_error(c):
    with pytest.raises(ClauseError):
        c.rules("kalshi:")
    with pytest.raises(ClauseError):
        c.pairs(tier="bogus")
    with pytest.raises(ClauseError):
        c.changes(since="yesterday-ish")
    with pytest.raises(ClauseError):
        c.pairs(against="kalshi")


def test_api_sync_returns_envelope(db, venues):
    r = Clause().sync(["kalshi"])
    assert r["schema_version"] == 1 and r["kalshi"]["seen"] == 1 and "poly" not in r


def test_no_data_hint_is_one_command(cli):
    for args in (["search", "x"], ["flags"], ["pairs"], ["changes"], ["match", "list"]):
        r = cli(*args, expect=0)
        assert "clause sync" in r.output and len(r.output.strip().splitlines()) <= 2, args


def test_help_has_quickstart(cli):
    out = cli("--help", expect=0).output
    assert "Quickstart" in out and "clause sync" in out and "clause pairs" in out and "clause check" in out


# ------------------------------------------------------------------ check


def test_check_same_contract_is_safe(c, cli):
    r = c.check(K_REF, P_REF)  # same contract but not vouched for yet -> never SAFE
    assert r["verdict"] == "NOT_SAFE" and any("unconfirmed" in x for x in r["reasons"])
    _confirm(cli, K_REF, P_REF, "poly")
    r = c.check(K_REF, P_REF)
    assert r["verdict"] == "SAFE" and r["safe"] and r["reasons"] == []
    validate(r, "check")
    res = cli("check", K_REF, P_REF, expect=0)
    assert "SAFE" in res.output and "NOT SAFE" not in res.output


def test_check_threshold_mismatch_is_not_safe_exit_1(db, venues, cli):
    venues.poly_events = [poly_event([poly_market(question="Will Bitcoin be above $150,000 on December 31, 2026?",
                                                    description=POLY_RULES.replace("$100,000", "$150,000"), groupItemTitle="150,000")])]
    cli("sync", expect=0)
    r = cli("check", K_REF, P_REF, "--json", expect=1).json()
    validate(r, "check")
    assert r["verdict"] == "NOT_SAFE" and r["reasons"]
    assert "NOT SAFE" in cli("check", K_REF, P_REF, expect=1).output


def test_check_unknown_market_exit_2(cli, venues):
    j = cli("check", K_REF, "poly:does-not-exist", "--json", expect=2).json()
    validate(j, "error")


def test_check_requires_kalshi_vs_other(c):
    r = c.check(K_REF, K_REF)
    assert r["verdict"] == "NOT_SAFE" and any("Kalshi vs another venue" in x for x in r["reasons"])


# ------------------------------------------------------------------ pairs


def test_pairs_empty_then_confirmed(cli, synced):
    assert cli("pairs", "--json", expect=0).json()["items"] == []
    mid = confirm_pair(cli)
    review = cli("pairs", "--tier", "all", "--json", expect=0).json()
    validate(review, "pairs")
    item = review["items"][0]
    assert item["match_id"] == mid and item["kalshi"]["ref"] == K_REF and item["other"]["ref"] == P_REF
    assert isinstance(item["gap"], float) and item["kalshi"]["price_age_s"] >= 0
    assert item["gap"] == pytest.approx(abs(item["kalshi"]["yes_price"] - item["other"]["yes_price"]), abs=1e-4)


def test_pairs_against_filter_and_human_table(cli, synced):
    confirm_pair(cli)
    assert cli("pairs", "--tier", "all", "--against", "polyus", "--json", expect=0).json()["items"] == []
    assert len(cli("pairs", "--tier", "all", "--against", "poly", "--json", expect=0).json()["items"]) == 1
    tbl = cli("pairs", "--tier", "all", expect=0).output  # human table renders; tier column never truncated
    assert any(t in tbl for t in ("tradeable", "strict", "review"))


def test_match_confirm_records_by(cli, synced):
    cli("match", "run", "--min-score", "0.5", expect=0)
    mid = cli("match", "list", "--json", expect=0).json()["items"][0]["match_id"]
    j = cli("match", "confirm", mid, "--by", "bot-7", "--json", expect=0).json()
    assert j["status"] == "confirmed" and j["by"] == "bot-7"


def test_match_run_against_validates(cli, synced):
    assert cli("match", "run", "--against", "kalshi", "--json", expect=1).json()["error"]
    # polyus has no markets in this fixture: a clear one-line error, not a crash
    assert "polyus" in cli("match", "run", "--against", "polyus", "--json", expect=1).json()["error"]


# ------------------------------------------------------------------ MCP (real subprocess, scripted stdio client)


def mcp_session(db, requests):
    import os

    env = {**os.environ, "CLAUSE_DB": str(db)}
    p = subprocess.run(
        [sys.executable, "-m", "clause.cli", "mcp"], input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert p.returncode == 0, p.stderr
    return [json.loads(l) for l in p.stdout.splitlines()]


def rpc(i, method, params=None):
    return {"jsonrpc": "2.0", "id": i, "method": method, **({"params": params} if params is not None else {})}


def test_mcp_roundtrip(db, venues, cli):
    cli("sync", expect=0)
    _confirm(cli, K_REF, P_REF, "poly")
    reqs = [
        rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        rpc(2, "tools/list"),
        rpc(3, "tools/call", {"name": "check", "arguments": {"a": K_REF, "b": P_REF}}),
        rpc(4, "tools/call", {"name": "rules", "arguments": {"ref": K_REF}}),
        rpc(5, "tools/call", {"name": "pairs", "arguments": {}}),
        rpc(6, "tools/call", {"name": "search", "arguments": {"query": "bitcoin"}}),
        rpc(7, "tools/call", {"name": "changes", "arguments": {}}),
        rpc(8, "tools/call", {"name": "rules", "arguments": {}}),
        rpc(9, "tools/call", {"name": "nope", "arguments": {}}),
        rpc(10, "bogus/method"),
        rpc(11, "ping"),
    ]
    r = {m["id"]: m for m in mcp_session(db, reqs)}
    assert len(r) == 11  # the notification got no reply
    assert r[1]["result"]["serverInfo"]["name"] == "clause" and "tools" in r[1]["result"]["capabilities"]
    tools = {t["name"]: t for t in r[2]["result"]["tools"]}
    assert set(tools) == {"rules", "check", "pairs", "search", "changes", "sync"}
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools.values())
    body = lambda i: json.loads(r[i]["result"]["content"][0]["text"])
    validate(body(3), "check")
    assert body(3)["verdict"] == "SAFE"
    validate(body(4), "rules")
    validate(body(5), "pairs")
    assert body(6)["items"] and body(7)["schema_version"] == 1
    assert r[8]["result"]["isError"] and "missing argument" in body(8)["error"]
    assert r[9]["result"]["isError"]
    assert r[10]["error"]["code"] == -32601
    assert r[11]["result"] == {}


def test_mcp_survives_garbage_and_keeps_stdout_clean(db):
    import os

    p = subprocess.run(
        [sys.executable, "-m", "clause.cli", "mcp"], input='not json\n[1]\n' + json.dumps(rpc(1, "ping")) + "\n",
        capture_output=True, text=True, env={**os.environ, "CLAUSE_DB": str(db)}, timeout=60,
    )
    lines = [json.loads(l) for l in p.stdout.splitlines()]  # every stdout line must be JSON-RPC
    assert lines[0]["error"]["code"] == -32700 and lines[1]["error"]["code"] == -32700 and lines[2]["result"] == {}


# ------------------------------------------------------------------ connect (temp HOME only)


def test_connect_print_does_nothing(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for agent in ("claude", "codex", "cursor"):
        j = cli("connect", agent, "--print", "--json", expect=0).json()
        assert j["printed_only"] and j["action"].startswith("would")
    assert list(tmp_path.iterdir()) == []


def test_connect_codex_idempotent_and_backs_up(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n')
    assert cli("connect", "codex", "--json", expect=0).json()["action"] == "added"
    text = cfg.read_text()
    assert 'model = "x"' in text and "[mcp_servers.other]" in text
    assert f'[mcp_servers.clause]\ncommand = {json.dumps(CMD)}\nargs = ["mcp"]' in text
    assert len(list(cfg.parent.glob("config.toml.bak-*"))) == 1
    assert cli("connect", "codex", "--json", expect=0).json()["action"] == "unchanged"
    assert cfg.read_text() == text and text.count("[mcp_servers.clause]") == 1


def test_connect_cursor_merges_and_is_idempotent(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".cursor" / "mcp.json"
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "added"  # no file yet: created, no backup
    assert json.loads(cfg.read_text()) == {"mcpServers": {"clause": {"command": CMD, "args": ["mcp"]}}}
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "added"
    got = json.loads(cfg.read_text())
    assert got["keep"] == 1 and got["mcpServers"]["other"] == {"command": "x"} and got["mcpServers"]["clause"] == {"command": CMD, "args": ["mcp"]}
    assert len(list(cfg.parent.glob("mcp.json.bak-*"))) == 1
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "unchanged"


def test_connect_cursor_refuses_broken_json(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".cursor" / "mcp.json"
    cfg.parent.mkdir()
    cfg.write_text("{not json")
    assert "not valid JSON" in cli("connect", "cursor", "--json", expect=1).json()["error"]
    assert cfg.read_text() == "{not json"
    for bad in ("[]", "null", '{"mcpServers": []}'):  # M2: wrong-shaped JSON is a clean error, not an AttributeError
        cfg.write_text(bad)
        assert "not valid JSON" in cli("connect", "cursor", "--json", expect=1).json()["error"]
        assert cfg.read_text() == bad


def test_connect_claude_runs_claude_cli(cli, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    real_which = api_mod.shutil.which
    monkeypatch.setattr(api_mod.shutil, "which", lambda n: "/bin/claude" if n == "claude" else real_which(n))
    monkeypatch.setattr(api_mod.subprocess, "run", fake_run)
    assert cli("connect", "claude", "--json", expect=0).json()["action"] == "added"
    assert calls == [["claude", "mcp", "add", "--scope", "user", "clause", "--", CMD, "mcp"]]
    monkeypatch.setattr(api_mod.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "MCP server clause already exists"))
    assert cli("connect", "claude", "--json", expect=0).json()["action"] == "unchanged"


def test_connect_unknown_agent(cli):
    assert "unknown agent" in cli("connect", "vim", "--json", expect=1).json()["error"]


# ------------------------------------------------------------------ bot-safety regressions (reviewer2)


def make_pair(cli, venues, poly_rules=POLY_RULES, confirm=True):
    """Sync, build the registry, optionally confirm via the CLI. Returns the match id."""
    cli("sync", expect=0)
    cli("match", "run", "--min-score", "0.5", expect=0)
    mid = cli("match", "list", "--json", expect=0).json()["items"][0]["match_id"]
    if confirm:
        cli("match", "confirm", mid, "--by", "t", expect=0)
    return mid


def edit_poly_threshold(cli, venues):
    venues.poly_events = [poly_event([poly_market(question="Will Bitcoin be above $150,000 on December 31, 2026?",
                                                    description=POLY_RULES.replace("$100,000", "$150,000"), groupItemTitle="150,000")])]
    cli("sync", expect=0)


def age_markets(db, seconds=3600):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    con = sqlite3.connect(db)
    con.execute("UPDATE markets SET last_seen=?", (old,))
    con.commit()
    con.close()


def test_h1_pairs_recomputes_differences_not_stale_ones(cli, venues, db):
    mid = make_pair(cli, venues, confirm=False)
    edit_poly_threshold(cli, venues)
    Clause().store.set_match_status(mid, "confirmed", by="race")  # a confirm that slipped past the CLI guard
    item = Clause().pairs("all")["items"][0]
    assert item["tier"] != "tradeable" and any(d["severity"] in ("high", "medium") for d in item["differences"])
    assert Clause().pairs("tradeable")["items"] == []
    assert Clause().check(K_REF, P_REF)["verdict"] == "NOT_SAFE"


def test_h1_confirm_refuses_material_difference_and_checks_expect(cli, venues, db):
    mid = make_pair(cli, venues, confirm=False)
    shown = cli("match", "show", mid, "--json", expect=0).json()
    token = shown["confirm_token"]
    assert len(token.split(":")) == 2 and all(len(x) == 8 for x in token.split(":"))
    assert cli("match", "confirm", mid, "--expect", "deadbeef:deadbeef", "--json", expect=1).json()["error"].startswith("rules changed")
    cli("match", "confirm", mid, "--expect", token, "--by", "bot", expect=0)
    cli("match", "reject", mid, expect=0)
    edit_poly_threshold(cli, venues)
    err = cli("match", "confirm", mid, "--json", expect=1).json()["error"]
    assert "refusing to confirm" in err and "THRESHOLD_DIFF" in err
    assert cli("match", "show", mid, "--json", expect=0).json()["rules_differ"]


def test_h2_check_is_not_weaker_than_tradeable(db, venues, cli):
    from clause.models import Market

    def mk(v, i, rules, status="active"):
        return Market(venue=v, id=i, event_id="e", event_title="Will the Fed cut rates in December 2026?", title="Will the Fed cut rates in December 2026?",
                      outcome=None, rules=rules, close_time="2026-12-31T22:00:00Z", status=status, yes_price=0.5)

    ok = "Resolves yes if the FOMC cuts rates at the December 2026 meeting."
    c = Clause()
    c.store.upsert_markets([mk("kalshi", "A", ""), mk("poly", "a", ""), mk("kalshi", "B", ok, None), mk("poly", "b", ok, None),
                            mk("kalshi", "C", ok, "initialized"), mk("poly", "c", ok, "inactive")])
    for a, b in (("A", "a"), ("B", "b"), ("C", "c")):
        r = c.check(f"kalshi:{a}", f"poly:{b}")
        assert r["verdict"] == "NOT_SAFE" and r["reasons"], (a, r)


def test_h2_registered_candidate_needs_tradeable_and_unregistered_strict_is_noted(cli, venues, db):
    mid = make_pair(cli, venues, confirm=False)
    r = Clause().check(K_REF, P_REF)  # registered but nobody confirmed it
    assert r["verdict"] == "NOT_SAFE" and r["match_id"] == mid
    cli("match", "confirm", mid, "--by", "t", expect=0)
    assert Clause().check(K_REF, P_REF)["verdict"] == "SAFE"


def test_h3_stale_data_demotes_pair_and_check(cli, venues, db):
    make_pair(cli, venues)
    assert Clause().pairs("tradeable")["items"]
    age_markets(db)
    assert Clause().pairs("tradeable")["items"] == []
    item = Clause().pairs("all")["items"][0]
    assert item["tier"] == "review" and any("stale data" in r and "clause sync" in r for r in item["reasons"])
    assert Clause().check(K_REF, P_REF, live=False)["verdict"] == "NOT_SAFE"  # stale snapshot: not safe
    assert Clause().check(K_REF, P_REF)["verdict"] == "SAFE"  # check fetches live by default, so it is fresh again
    assert api_mod.FRESH_SECONDS == 600


def test_check_falls_back_to_snapshot_when_venue_is_unreachable(cli, venues, db):
    make_pair(cli, venues)
    venues.overrides["https://api.elections.kalshi.com"] = httpx.ConnectError("offline")
    r = Clause().check(K_REF, P_REF)
    assert any("venue unreachable" in n for n in r["notes"])  # said so, and the snapshot is fresh -> still SAFE
    assert r["verdict"] == "SAFE"
    age_markets(db)
    assert Clause().check(K_REF, P_REF)["verdict"] == "NOT_SAFE"  # stale snapshot is never SAFE


def test_check_registers_a_strong_unregistered_pair_for_one_step_confirm(cli, venues, db):
    cli("sync", expect=0)
    r = Clause().check(K_REF, P_REF)
    assert r["verdict"] == "NOT_SAFE" and r["match_id"] and "unconfirmed" in r["reasons"][0]
    cli("match", "confirm", r["match_id"], "--by", "t", expect=0)
    assert Clause().check(K_REF, P_REF)["verdict"] == "SAFE"


def test_m4_strict_tier_is_unconfirmed_strict_matches(cli, venues, db):
    mid = make_pair(cli, venues, confirm=False)
    strict = Clause().pairs("strict")["items"]
    assert [i["match_id"] for i in strict] == [mid] and strict[0]["reasons"] == ["unconfirmed: strict auto-match only"]
    cli("match", "confirm", mid, "--by", "t", expect=0)
    assert Clause().pairs("strict")["items"] == []  # confirmed pairs are tradeable (or review), never strict
    assert [i["tier"] for i in Clause().pairs("all")["items"]] == ["tradeable"]


def test_m1_codex_existing_clause_in_any_toml_spelling_is_left_alone(tmp_path):
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    for text in ('[mcp_servers]\nclause = { command = "mine", args = ["x"] }\n', "[ mcp_servers.'clause' ]\ncommand = \"mine\"\n",
                 'mcp_servers.clause.command = "mine"\n'):
        cfg.write_text(text)
        assert api_mod.connect("codex", home=tmp_path)["action"] == "exists_custom"
        assert cfg.read_text() == text and not list(cfg.parent.glob("*.bak*"))


def test_m1_codex_refuses_edit_that_would_break_the_file(tmp_path):
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('mcp_servers = { other = { command = "x" } }\n')  # appending [mcp_servers.clause] would be a TOML error
    with pytest.raises(ClauseError, match="by hand"):
        api_mod.connect("codex", home=tmp_path)
    assert cfg.read_text() == 'mcp_servers = { other = { command = "x" } }\n'
    cfg.write_text("not = [toml")
    with pytest.raises(ClauseError, match="not valid TOML"):
        api_mod.connect("codex", home=tmp_path)


def test_m1_codex_honors_codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    r = api_mod.connect("codex")
    assert r["path"] == str(tmp_path / "elsewhere" / "config.toml") and (tmp_path / "elsewhere" / "config.toml").exists()


def test_m2_cursor_keeps_mode_follows_symlink_keeps_custom_entry(tmp_path):
    real = tmp_path / "dotfiles" / "mcp.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"mcpServers": {"clause": {"command": "/opt/mine", "args": ["serve"]}, "名前": {"command": "é"}}}, ensure_ascii=False))
    real.chmod(0o600)
    link = tmp_path / ".cursor" / "mcp.json"
    link.parent.mkdir()
    link.symlink_to(real)
    r = api_mod.connect("cursor", home=tmp_path)
    assert r["action"] == "exists_custom" and json.loads(real.read_text())["mcpServers"]["clause"]["command"] == "/opt/mine"
    assert api_mod.connect("cursor", home=tmp_path, force=True)["action"] == "updated"
    assert link.is_symlink() and real.stat().st_mode & 0o777 == 0o600
    assert "名前" in real.read_text() and json.loads(real.read_text())["mcpServers"]["clause"]["command"] == CMD


def test_l4_mcp_negotiates_protocol_version():
    from clause import mcp_server

    c = Clause.__new__(Clause)
    got = lambda v: mcp_server.handle(c, rpc(1, "initialize", {"protocolVersion": v}))["result"]["protocolVersion"]
    assert got("2025-11-25") == "2025-11-25" and got("2024-11-05") == "2024-11-05"
    assert got("2099-01-01") == "2025-06-18" and got(None) == "2025-06-18"


def test_l5_limits_are_capped(c):
    from clause import mcp_server

    assert api_mod.MAX_LIMIT == 200
    seen = {}
    c.store.list_matches = lambda status, differ, min_score, limit: seen.setdefault("n", limit) and []
    c.pairs("all", limit=10**9)
    assert seen["n"] <= api_mod.SCAN_ROWS
    c.search = lambda q, v=None, limit=20: {"limit": limit}
    res = mcp_server.call_tool(c, "search", {"query": "x", "limit": 10**9})
    assert json.loads(res["content"][0]["text"])["limit"] == 200
