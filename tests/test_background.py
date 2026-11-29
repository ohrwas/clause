"""Self-serve data for agents: one background sync loop per database, and the MCP `sync` tool."""

import json
import subprocess
import sys
import threading

from conftest import polyus_market

from clause import background
from clause.api import Clause, data_status
from clause.mcp_server import call_tool


def test_only_one_sync_loop_per_database(tmp_path):
    db = tmp_path / "c.db"
    assert not background.running(db)
    with background.sync_lock(db) as first:
        assert first and background.running(db)
        with background.sync_lock(db) as second:
            assert second is False  # a second loop would just exit
    assert not background.running(db)


def test_start_does_nothing_when_a_loop_already_runs(tmp_path, monkeypatch):
    db = tmp_path / "c.db"
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a) or object())
    with background.sync_lock(db):
        assert background.start(db) is None and started == []
    assert background.start(db) is not None and len(started) == 1
    cmd = started[0][0]
    assert cmd[1:] == ["-m", "clause", "sync", "--loop", "--interval", "300"]  # gentle default


def test_background_interval_is_configurable_with_a_floor(monkeypatch):
    monkeypatch.setenv("CLAUSE_SYNC_INTERVAL", "90")
    assert background.interval() == 90
    monkeypatch.setenv("CLAUSE_SYNC_INTERVAL", "5")
    assert background.interval() == 60  # never hammer the venues
    monkeypatch.setenv("CLAUSE_SYNC_INTERVAL", "soon")
    assert background.interval() == 300


def test_loop_stops_when_the_agent_process_is_gone(monkeypatch):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    monkeypatch.setenv(background.PARENT_ENV, str(dead.pid))
    stop = threading.Event()
    background.exit_with_parent(stop)
    assert stop.wait(5)


def test_autosync_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("CLAUSE_AUTOSYNC", "0")
    assert not background.autosync_enabled()
    monkeypatch.setenv("CLAUSE_AUTOSYNC", "1")
    assert background.autosync_enabled()


def test_data_status_empty_then_fresh(cli, venues):
    venues.polyus_markets = [polyus_market()]
    c = Clause()
    st = data_status(c.store)
    assert st["venues"] == {} and not st["fresh"] and "clause sync" in st["message"]
    cli("sync", expect=0)
    st = data_status(Clause().store)
    assert st["fresh"] and all(v["markets"] > 0 and v["fresh"] and v["complete"] for v in st["venues"].values())


def test_partial_data_is_not_reported_fresh(cli, venues):
    """Markets fetched one at a time (check/rules) before any full sync must not read as 'fresh'."""
    cli("rules", "kalshi:KXBTC-26DEC31-T100000", "--live", expect=0)
    st = data_status(Clause().store, running=True)
    assert not st["fresh"] and "First sync in progress" in st["message"]


def test_mcp_sync_tool_reports_status_and_data_tools_explain_empty_db(cli, venues):
    c = Clause()
    res = json.loads(call_tool(c, "sync", {})["content"][0]["text"])
    assert res["schema_version"] == 1 and res["background_sync"] is False and "clause sync" in res["message"]
    pairs = json.loads(call_tool(c, "pairs", {})["content"][0]["text"])
    assert pairs["items"] == [] and "background sync" in pairs["note"]


def test_status_shows_freshness(cli, venues):
    venues.polyus_markets = [polyus_market()]
    cli("sync", expect=0)
    j = cli("status", "--json", expect=0).json()
    assert j["fresh"] is True and j["background_sync"] is False and j["trust_strict"] is False
    assert "fresh" in cli("status", expect=0).output


def test_second_sync_loop_exits_cleanly_when_one_holds_the_lock(cli, venues, db):
    with background.sync_lock(db):
        r = cli("sync", "--loop", "--interval", "60", expect=0)
    assert "already keeping" in r.output


def test_a_few_checked_markets_are_not_data_for_pairs(cli, venues):
    """After a couple of live `rules`/`check` calls, pairs/search must still say to run `clause sync`."""
    cli("rules", "kalshi:KXBTC-26DEC31-T100000", "--live", expect=0)
    assert "clause sync" in cli("pairs").output
    cli("sync", expect=0)
    assert "clause sync" not in cli("pairs").output.split("No tradeable")[0]


def test_half_finished_first_sync_is_not_data_but_old_synced_dbs_are(tmp_path):
    from clause.api import has_data
    from clause.models import Market
    from clause.store import Store
    s = Store(tmp_path / "new.db")  # new DB: tracked from the start
    s.upsert_markets([Market(venue="kalshi", id=f"K-{i}", event_id="E", event_title="E", title="T", outcome=None,
                             rules="r") for i in range(50)])
    assert not has_data(s)  # markets streaming in, but no venue has finished a full sync
    s.set_full_sync("kalshi", "2026-01-01T00:00:00+00:00")
    assert has_data(s)
    old = tmp_path / "old.db"  # a database from before tracking existed: already-synced venues count
    s2 = Store(old)
    s2.upsert_markets([Market(venue="poly", id="p1", event_id="E", event_title="E", title="T", outcome=None, rules="r")])
    s2.db.execute("DELETE FROM meta WHERE key LIKE 'full_sync%'")
    s2.db.commit()
    assert has_data(Store(old))
