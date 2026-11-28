"""Python API, JSON schema, `check`/`pairs`, MCP server and `connect`. Network is faked (see conftest.py)."""

from __future__ import annotations

import json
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

SCHEMA = json.loads((__import__("pathlib").Path(clause.__file__).parent / "schema.json").read_text())


def validate(obj, name):
    Draft202012Validator({"$ref": f"#/$defs/{name}", "$defs": SCHEMA["$defs"]}).validate(obj)


@pytest.fixture
def c(db, venues):
    cl = Clause()
    cl.sync()
    return cl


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
    r = c.check(K_REF, P_REF)
    assert r["verdict"] == "SAFE" and r["safe"] and r["reasons"] == []
    validate(r, "check")
    res = cli("check", K_REF, P_REF, expect=0)
    assert "SAFE" in res.output and "NOT SAFE" not in res.output


def test_check_threshold_mismatch_is_not_safe_exit_1(db, venues, cli):
    venues.poly_events = [poly_event([poly_market(question="Will Bitcoin be above $150,000 on December 31, 2026?",
                                                    description=POLY_RULES.replace("$100,000", "$150,000"))])]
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
    assert "review" in cli("pairs", "--tier", "all", expect=0).output  # human table renders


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
    assert set(tools) == {"rules", "check", "pairs", "search", "changes"}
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
    for agent in ("claude", "codex", "cursor"):
        j = cli("connect", agent, "--print", "--json", expect=0).json()
        assert j["printed_only"] and j["action"].startswith("would")
    assert list(tmp_path.iterdir()) == []


def test_connect_codex_idempotent_and_backs_up(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n')
    assert cli("connect", "codex", "--json", expect=0).json()["action"] == "added"
    text = cfg.read_text()
    assert 'model = "x"' in text and "[mcp_servers.other]" in text
    assert '[mcp_servers.clause]\ncommand = "clause"\nargs = ["mcp"]' in text
    assert len(list(cfg.parent.glob("config.toml.bak-*"))) == 1
    assert cli("connect", "codex", "--json", expect=0).json()["action"] == "unchanged"
    assert cfg.read_text() == text and text.count("[mcp_servers.clause]") == 1


def test_connect_cursor_merges_and_is_idempotent(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".cursor" / "mcp.json"
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "added"  # no file yet: created, no backup
    assert json.loads(cfg.read_text()) == {"mcpServers": {"clause": {"command": "clause", "args": ["mcp"]}}}
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "added"
    got = json.loads(cfg.read_text())
    assert got["keep"] == 1 and got["mcpServers"]["other"] == {"command": "x"} and got["mcpServers"]["clause"]["args"] == ["mcp"]
    assert len(list(cfg.parent.glob("mcp.json.bak-*"))) == 1
    assert cli("connect", "cursor", "--json", expect=0).json()["action"] == "unchanged"


def test_connect_cursor_refuses_broken_json(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".cursor" / "mcp.json"
    cfg.parent.mkdir()
    cfg.write_text("{not json")
    assert "not valid JSON" in cli("connect", "cursor", "--json", expect=1).json()["error"]
    assert cfg.read_text() == "{not json"


def test_connect_claude_runs_claude_cli(cli, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(api_mod.shutil, "which", lambda n: "/bin/claude")
    monkeypatch.setattr(api_mod.subprocess, "run", fake_run)
    assert cli("connect", "claude", "--json", expect=0).json()["action"] == "added"
    assert calls == [["claude", "mcp", "add", "--scope", "user", "clause", "--", "clause", "mcp"]]
    monkeypatch.setattr(api_mod.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "MCP server clause already exists"))
    assert cli("connect", "claude", "--json", expect=0).json()["action"] == "unchanged"


def test_connect_unknown_agent(cli):
    assert "unknown agent" in cli("connect", "vim", "--json", expect=1).json()["error"]
