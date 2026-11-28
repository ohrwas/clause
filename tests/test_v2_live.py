"""Live sync loop, watch --pairs events, JSONL event envelope. Offline; loops are bounded."""

from __future__ import annotations

import pytest

from conftest import POLY_RULES, assert_schema, polyus_market

U_SLUG = "bitcoin-above-100k-dec-31-2026"
U_REF = f"polyus:{U_SLUG}"
EVENT_NAMES = {"rules_changed", "pair_demoted", "market_closed", "error", "heartbeat", "cycle_done"}


def check_event(e):
    assert e["schema_version"] == 1
    assert e["event"] in EVENT_NAMES
    assert e["at"].endswith("Z") or "+00:00" in e["at"]
    assert_schema(e, "event")


@pytest.fixture
def us(venues):
    venues.polyus_markets = [polyus_market()]
    return venues


@pytest.fixture
def confirmed(cli, us):
    cli("sync", expect=0)
    cli("match", "run", "--against", "polyus", "--json", expect=0)
    mid = [m for m in cli("match", "list", "--json", expect=0).json()["items"] if U_REF in str(m)][0]["match_id"]
    cli("match", "confirm", mid, "--by", "tester", expect=0)
    return mid


# ------------------------------------------------------------------ live.py directly


def _store(db):
    from clause.store import Store
    return Store(db)


def _factory():
    from clause.http import Http
    return Http  # Http.get_json is patched by the `venues` fixture


def test_sync_cycle_runs_all_venues_and_returns_stats(db, us):
    from clause import live
    store = _store(db)
    events = []
    stats = live.sync_cycle(store, _factory(), ["kalshi", "poly", "polyus"], events.append)
    assert set(stats) >= {"kalshi", "poly", "polyus"} or "venues" in stats
    assert store.counts()["kalshi"] == 1


def test_sync_cycle_emits_rules_changed_on_edit(db, us):
    from clause import live
    store = _store(db)
    live.sync_cycle(store, _factory(), ["polyus"], lambda e: None)
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " Added a new clause about delays.")]
    events = []
    live.sync_cycle(store, _factory(), ["polyus"], events.append)
    ch = [e for e in events if e["event"] == "rules_changed"]
    assert len(ch) == 1 and ch[0]["ref"] == U_REF
    for e in events:
        check_event(e)


def test_sync_cycle_failing_venue_does_not_stop_others(db, us):
    import httpx
    from clause import live
    from conftest import GATEWAY
    us.overrides[f"{GATEWAY}/v1/markets"] = httpx.ConnectError("down")
    store = _store(db)
    events = []
    live.sync_cycle(store, _factory(), ["kalshi", "polyus"], events.append)
    assert store.counts()["kalshi"] == 1
    assert any(e["event"] == "error" for e in events)


def test_run_loop_is_bounded_by_stop(db, us):
    import threading
    from clause import live
    store = _store(db)
    stop = threading.Event()
    events = []

    def on_event(e):
        events.append(e)
        if e["event"] == "cycle_done":
            stop.set()

    stop.wait = lambda *_a, **_k: stop.is_set()  # never really wait
    live.run_loop(store, ["kalshi", "polyus"], 1, on_event, stop)
    assert [e for e in events if e["event"] == "cycle_done"]
    for e in events:
        check_event(e)


def test_run_loop_two_cycles_sees_edit_between(db, us):
    import threading
    from clause import live
    store = _store(db)
    stop = threading.Event()
    events, cycles = [], []

    def on_event(e):
        events.append(e)
        if e["event"] == "cycle_done":
            cycles.append(e)
            if len(cycles) == 1:
                us.polyus_markets = [polyus_market(rules=POLY_RULES + " Brand new sentence.")]
            else:
                stop.set()

    live.run_loop(store, ["polyus"], 1, on_event, stop)
    assert [e["ref"] for e in events if e["event"] == "rules_changed"] == [U_REF]


def test_watch_refs_emits_rules_changed_and_pair_demoted(db, us, confirmed):
    import threading
    from clause import live
    store = _store(db)
    stop = threading.Event()
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " The exchange may void the market at its discretion.")]
    events = []

    def on_event(e):
        events.append(e)
        if e["event"] == "pair_demoted" or sum(x["event"] == "heartbeat" for x in events) >= 3:
            stop.set()  # bounded: never spin forever if the event never comes

    live.watch_refs(store, [U_REF, "kalshi:KXBTC-26DEC31-T100000"], 1, on_event, stop)
    names = [e["event"] for e in events]
    assert "rules_changed" in names and "pair_demoted" in names
    dem = [e for e in events if e["event"] == "pair_demoted"][0]
    assert U_REF in str(dem)
    for e in events:
        check_event(e)


def test_watch_refs_bad_ref_emits_error_and_continues(db, us, confirmed):
    import threading
    from clause import live
    store = _store(db)
    stop = threading.Event()
    events = []

    def on_event(e):
        events.append(e)
        if any(x["event"] == "error" for x in events) or len(events) > 20:
            stop.set()

    live.watch_refs(store, ["polyus:does-not-exist", U_REF], 1, on_event, stop)
    assert any(e["event"] == "error" for e in events)


# ------------------------------------------------------------------ CLI wiring


def test_sync_loop_cli_bounded(cli, us, monkeypatch):
    """`sync --loop` must stop; we make the sleep between cycles raise KeyboardInterrupt after 2 cycles."""
    import time
    n = {"c": 0}

    def fake_sleep(_s):
        n["c"] += 1
        if n["c"] >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", fake_sleep)
    r = cli("sync", "--loop", "--interval", "1")
    assert r.exit_code in (0, 130)
    evs = r.jsonl()
    assert [e for e in evs if e["event"] == "cycle_done"]
    for e in evs:
        check_event(e)


def test_watch_run_pairs_once_emits_pair_demoted(cli, us, confirmed):
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " Discretionary delay clause.")]
    r = cli("watch", "run", "--pairs", "--once", expect=0)
    evs = r.jsonl()
    for e in evs:
        check_event(e)
    assert any(e["event"] == "pair_demoted" and U_REF in str(e) for e in evs)


def test_watch_run_pairs_once_quiet_when_nothing_changed(cli, us, confirmed):
    r = cli("watch", "run", "--pairs", "--once", expect=0)
    assert not [e for e in r.jsonl() if e["event"] in ("pair_demoted", "rules_changed")]


def test_watch_run_legacy_events_gain_envelope(cli, us):
    cli("sync", expect=0)
    cli("watch", "add", U_REF, expect=0)
    us.polyus_markets = [polyus_market(rules=POLY_RULES + " Changed.")]
    evs = cli("watch", "run", "--once", expect=0).jsonl()
    ch = [e for e in evs if e["event"] == "rules_changed"]
    assert ch and ch[0]["schema_version"] == 1
    check_event(ch[0])
