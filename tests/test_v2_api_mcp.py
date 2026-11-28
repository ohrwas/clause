"""Python API parity with --json, MCP stdio round trip, `connect`, and first-run UX."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import assert_schema, polyus_market

K_REF = "kalshi:KXBTC-26DEC31-T100000"
U_REF = "polyus:bitcoin-above-100k-dec-31-2026"
P_REF = "poly:bitcoin-above-100k-dec-31-2026"


@pytest.fixture
def us(venues):
    venues.polyus_markets = [polyus_market()]
    return venues


@pytest.fixture
def ready(cli, us):
    """DB with all three venues synced and the kalshi<->polyus pair confirmed."""
    cli("sync", expect=0)
    cli("match", "run", "--against", "polyus", "--json", expect=0)
    mid = [m for m in cli("match", "list", "--json", expect=0).json()["items"] if U_REF in str(m)][0]["match_id"]
    cli("match", "confirm", mid, "--by", "tester", expect=0)
    return mid


# ------------------------------------------------------------------ Python API


def _api(db):
    from clause import Clause
    return Clause(db=str(db))


def test_api_exports():
    import clause
    assert clause.SCHEMA_VERSION == 1
    assert issubclass(clause.ClauseError, ValueError)


def test_api_rules_matches_cli_json(cli, ready, db):
    assert _api(db).rules(K_REF) == cli("rules", K_REF, "--json", expect=0).json()


def test_api_rules_live_polyus(cli, us, db):
    assert _api(db).rules(U_REF, live=True)["ref"] == U_REF


def test_api_pairs_matches_cli_json(cli, ready, db):
    api = _api(db).pairs(tier="tradeable", against="polyus")
    assert api == cli("pairs", "--against", "polyus", "--json", expect=0).json()
    assert api["schema_version"] == 1 and len(api["items"]) == 1
    assert_schema(api, "pairs")


def _confirm(cli, k, o, against):
    """SAFE requires a confirmed pair: register it, then vouch for it."""
    from clause.match import match_id
    cli("match", "run", "--against", against, "--min-score", "0.5", expect=0)
    cli("match", "confirm", match_id(k, o), "--by", "tester", expect=0)


def test_api_check_safe_and_not_safe(cli, us, db):
    cli("sync", expect=0)
    c = _api(db)
    assert c.check(K_REF, U_REF)["verdict"] == "NOT_SAFE"  # unconfirmed is never SAFE
    _confirm(cli, K_REF, U_REF, "polyus")
    j = c.check(K_REF, U_REF)
    assert j["verdict"] == "SAFE"
    assert j == cli("check", K_REF, U_REF, "--json", expect=0).json()
    us.polyus_markets = [polyus_market(
        rules="This market resolves Yes if Bitcoin is above $105,000 on December 31, 2026.",
        question="Will Bitcoin be above $105,000 on December 31, 2026?")]
    cli("sync", "--venue", "polyus", expect=0)
    assert c.check(K_REF, U_REF)["verdict"] == "NOT_SAFE"


def test_api_compare_matches_diff_json(cli, us, db):
    cli("sync", expect=0)
    assert _api(db).compare(K_REF, U_REF) == cli("diff", K_REF, U_REF, "--json", expect=0).json()


def test_api_sync_and_changes(cli, us, db):
    c = _api(db)
    s = c.sync(["polyus"])
    assert "polyus" in json.dumps(s)
    assert c.changes("24h")["items"] == []


def test_api_raises_clause_error_for_user_errors(us, db):
    from clause import ClauseError
    c = _api(db)
    with pytest.raises(ClauseError):
        c.rules("not a ref")
    with pytest.raises(ClauseError):
        c.pairs(tier="tradeable", against="nonsense")


def test_api_watch_is_a_generator_of_events(cli, us, ready, db):
    import itertools
    us.polyus_markets = [polyus_market(rules="Changed rules: resolves Yes if BTC closes above $100,000, per BRTI.")]
    gen = _api(db).watch([U_REF], 1)
    evs = list(itertools.islice(gen, 2))
    assert evs and all(e["schema_version"] == 1 for e in evs)


def test_api_default_db_is_created_automatically(tmp_path, monkeypatch):
    from clause import Clause
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUSE_DB", raising=False)
    c = Clause()
    assert c.pairs(tier="tradeable")["items"] == []
    assert (tmp_path / ".clause").exists()


# ------------------------------------------------------------------ MCP stdio


class McpProc:
    def __init__(self, db):
        env = dict(os.environ, CLAUSE_DB=str(db))
        self.p = subprocess.Popen(
            [sys.executable, "-c", "from clause.cli import app; app()", "mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        self.n = 0

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        while True:
            line = self.p.stdout.readline()
            assert line, f"MCP server closed stdout; stderr={self.p.stderr.read()}"
            resp = json.loads(line)
            if resp.get("id") == self.n:
                return resp

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


@pytest.fixture
def mcp(ready, db):
    m = McpProc(db)
    r = m.send("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "0"},
    })
    assert r["result"]["serverInfo"]["name"]
    m.send("notifications/initialized", notify=True)
    yield m
    m.close()


def test_mcp_lists_the_documented_tools(mcp):
    tools = {t["name"] for t in mcp.send("tools/list")["result"]["tools"]}
    assert {"rules", "check", "pairs", "search", "changes"} <= tools
    for t in mcp.send("tools/list")["result"]["tools"]:
        assert t["description"] and t["inputSchema"]["type"] == "object"


def _call(mcp, name, args):
    r = mcp.send("tools/call", {"name": name, "arguments": args})
    assert "error" not in r, r
    res = r["result"]
    text = "".join(c["text"] for c in res["content"] if c["type"] == "text")
    return res, json.loads(text)


def test_mcp_pairs_returns_envelope(mcp):
    res, j = _call(mcp, "pairs", {"tier": "tradeable", "against": "polyus"})
    assert not res.get("isError") and j["schema_version"] == 1 and len(j["items"]) == 1


def test_mcp_search_and_changes(mcp):
    _, j = _call(mcp, "search", {"query": "bitcoin"})
    assert j["items"]
    _, j = _call(mcp, "changes", {})
    assert j["schema_version"] == 1


def test_mcp_check_reports_verdict_from_local_data(mcp):
    _, j = _call(mcp, "check", {"a": K_REF, "b": U_REF})
    assert j["verdict"] in ("SAFE", "NOT_SAFE")


def test_mcp_bad_ref_is_tool_error_not_crash(mcp):
    r = mcp.send("tools/call", {"name": "rules", "arguments": {"ref": "bogus:::"}})
    res = r.get("result", {})
    assert "error" in r or res.get("isError")
    assert mcp.send("tools/list")["result"]["tools"]  # server survived


def test_mcp_unknown_tool_is_an_error(mcp):
    r = mcp.send("tools/call", {"name": "no_such_tool", "arguments": {}})
    assert "error" in r or r["result"].get("isError")


# ------------------------------------------------------------------ connect


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.delenv("CODEX_HOME", raising=False)  # connect honours CODEX_HOME; keep it inside the temp HOME
    return tmp_path


def _is_clause_cmd(cmd) -> bool:
    # connect writes the absolute path of the clause executable (so GUI apps without ~/.local/bin on PATH work)
    return isinstance(cmd, str) and Path(cmd).name == "clause"


@pytest.fixture
def fake_run(monkeypatch):
    calls = []

    def run(cmd, *a, **k):
        calls.append(list(cmd) if not isinstance(cmd, str) else cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/local/bin/{name}")
    return calls


@pytest.mark.parametrize("agent,needle", [
    ("claude", "mcp add"),
    ("codex", "mcp_servers.clause"),
    ("cursor", "mcpServers"),
])
def test_connect_print_shows_plan_and_changes_nothing(cli, home, fake_run, agent, needle):
    r = cli("connect", "--print", agent, expect=0)
    assert needle in r.output and "clause" in r.output and "mcp" in r.output
    assert fake_run == []
    assert not (home / ".codex").exists() and not (home / ".cursor").exists()


def test_connect_unknown_agent_is_clean_error(cli, home, fake_run):
    r = cli("connect", "emacs")
    assert r.exit_code != 0 and fake_run == []


def test_connect_claude_runs_claude_mcp_add(cli, home, fake_run):
    cli("connect", "claude", expect=0)
    assert any(c[:3] == ["claude", "mcp", "add"] and "clause" in c and _is_clause_cmd(c[-2]) and c[-1] == "mcp" for c in fake_run
               if isinstance(c, list)), fake_run


def test_connect_claude_missing_cli_is_clean_error(cli, home, monkeypatch, fake_run):
    monkeypatch.setattr("shutil.which", lambda *a, **k: None)
    r = cli("connect", "claude")
    assert r.exit_code != 0 and r.output.strip()


def test_connect_cursor_creates_config_and_is_idempotent(cli, home, fake_run):
    cli("connect", "cursor", expect=0)
    p = home / ".cursor" / "mcp.json"
    entry = json.loads(p.read_text())["mcpServers"]["clause"]
    assert _is_clause_cmd(entry["command"]) and entry["args"] == ["mcp"]
    first = p.read_text()
    cli("connect", "cursor", expect=0)
    assert p.read_text() == first


def test_connect_cursor_keeps_existing_entries_and_backs_up(cli, home, fake_run):
    p = home / ".cursor" / "mcp.json"
    p.parent.mkdir()
    original = {"mcpServers": {"other": {"command": "x", "args": ["y"]}}, "extra": 1}
    p.write_text(json.dumps(original))
    cli("connect", "cursor", expect=0)
    j = json.loads(p.read_text())
    assert j["mcpServers"]["other"] == {"command": "x", "args": ["y"]} and j["extra"] == 1
    assert "clause" in j["mcpServers"]
    backups = [f for f in p.parent.iterdir() if f != p]
    assert backups and json.loads(backups[0].read_text()) == original


def test_connect_cursor_invalid_existing_json_is_not_clobbered(cli, home, fake_run):
    p = home / ".cursor" / "mcp.json"
    p.parent.mkdir()
    p.write_text("{ not json")
    r = cli("connect", "cursor")
    assert r.exit_code != 0
    assert p.read_text() == "{ not json"


def test_connect_codex_creates_toml_and_is_idempotent(cli, home, fake_run):
    import tomllib
    cli("connect", "codex", expect=0)
    p = home / ".codex" / "config.toml"
    t = tomllib.loads(p.read_text())
    assert _is_clause_cmd(t["mcp_servers"]["clause"]["command"]) and t["mcp_servers"]["clause"]["args"] == ["mcp"]
    first = p.read_text()
    cli("connect", "codex", expect=0)
    assert p.read_text() == first
    assert p.read_text().count("[mcp_servers.clause]") == 1


def test_connect_codex_keeps_existing_config_and_backs_up(cli, home, fake_run):
    import tomllib
    p = home / ".codex" / "config.toml"
    p.parent.mkdir()
    original = 'model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "x"\nargs = ["y"]\n'
    p.write_text(original)
    cli("connect", "codex", expect=0)
    t = tomllib.loads(p.read_text())
    assert t["model"] == "gpt-5" and t["mcp_servers"]["other"]["command"] == "x"
    assert _is_clause_cmd(t["mcp_servers"]["clause"]["command"])
    backups = [f for f in p.parent.iterdir() if f != p]
    assert backups and backups[0].read_text() == original


def test_connect_never_writes_real_home(cli, home, fake_run):
    real = Path(os.path.expanduser("~"))
    assert real == home  # guard: HOME override is honoured, so nothing below can touch the real one


# ------------------------------------------------------------------ first run


def test_first_run_creates_db_automatically(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from clause.cli import app
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUSE_DB", raising=False)
    r = CliRunner().invoke(app, ["status", "--json"])
    assert r.exit_code == 0 and (tmp_path / ".clause" / "clause.db").exists()


@pytest.mark.parametrize("args", [
    ["pairs"], ["search", "bitcoin"], ["flags"], ["changes"], ["match", "list"],
])
def test_empty_db_first_run_message_names_the_one_command(cli, args):
    r = cli(*args, expect=0)
    assert "clause sync" in r.output


def test_empty_db_check_unknown_markets_is_exit_2(cli, venues):
    r = cli("check", K_REF, "polyus:nope")
    assert r.exit_code == 2 and r.output.strip()  # 2 = could not check; never 0 (SAFE)


def test_empty_db_check_json_is_error_envelope(cli, venues):
    r = cli("check", "kalshi:NOPE", "polyus:nope", "--json")
    j = r.json()
    assert r.exit_code == 2 and j["schema_version"] == 1 and j["error"]
    assert_schema(j, "error")
