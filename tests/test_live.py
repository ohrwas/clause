"""live.py with fake venues and a fake clock. No network, no real sleeping."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from clause import live
from clause.models import Market
from clause.store import Store


class FakeHttp:
    class client:
        @staticmethod
        def close():
            pass


class FakeClock:
    """Stands in for threading.Event: wait() advances fake time instead of sleeping, and stops after N waits."""

    def __init__(self, max_waits=2):
        self.now, self.waits, self.max_waits, self._set = 0.0, [], max_waits, False

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.now += timeout or 0
        if len(self.waits) >= self.max_waits:
            self._set = True
        return self._set


def mk(venue, ident, rules="It resolves yes if the thing happens. It resolves no otherwise.", status="active"):
    return Market(venue=venue, id=ident, event_id="E", event_title="Event", title=f"Title {ident}", outcome=None,
                  rules=rules, status=status, url=f"https://x/{ident}")


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


@pytest.fixture
def feeds(monkeypatch):
    """feeds[venue] = list of Markets (or a callable returning an iterator) served by the fake iter_markets."""
    feeds: dict = {}

    def fake_iter(http, venue, max_events=None, on_skip=None):
        f = feeds[venue]
        return f() if callable(f) else iter(list(f))

    monkeypatch.setattr(live, "iter_markets", fake_iter)
    return feeds


def run(store, venues, events, stop=None):
    return live.sync_cycle(store, FakeHttp, venues, events.append, stop)


def names(events):
    return [e["event"] for e in events]


def test_cycle_fetches_venues_in_parallel(store, feeds):
    barrier = threading.Barrier(2, timeout=5)  # both venue threads must be inside iter_markets at once

    def rendezvous(venue):
        def gen():
            barrier.wait()
            yield mk(venue, "a")
        return gen

    feeds["kalshi"], feeds["poly"] = rendezvous("kalshi"), rendezvous("poly")
    ev = []
    res = run(store, ["kalshi", "poly"], ev)
    assert res["errors"] == [] and {v: r["seen"] for v, r in res["venues"].items()} == {"kalshi": 1, "poly": 1}
    done = [e for e in ev if e["event"] == "cycle_done"]
    assert len(done) == 1 and set(done[0]["venues"]) == {"kalshi", "poly"}
    assert done[0]["schema_version"] == 1 and done[0]["at"]
    assert all("seconds" in r for r in done[0]["venues"].values())


def test_only_the_calling_thread_writes(store, feeds):
    feeds["kalshi"] = [mk("kalshi", f"K{i}") for i in range(4500)]
    feeds["poly"] = [mk("poly", f"p{i}") for i in range(4500)]
    writers, orig = set(), store.upsert_markets

    def spy(batch, at=None):
        writers.add(threading.get_ident())
        return orig(batch, at)

    store.upsert_markets = spy
    res = run(store, ["kalshi", "poly"], [])
    assert writers == {threading.get_ident()}
    assert res["venues"]["kalshi"]["seen"] == 4500 and store.live_count("poly") == 4500
    # database is intact and a second cycle sees no changes
    assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert run(store, ["kalshi", "poly"], [])["venues"]["poly"]["changed"] == 0


def test_rules_changed_event_carries_sentence_diff(store, feeds):
    feeds["kalshi"] = [mk("kalshi", "A")]
    run(store, ["kalshi"], [])
    feeds["kalshi"] = [mk("kalshi", "A", rules="It resolves yes if the thing happens. It resolves no after June 1.")]
    ev = []
    run(store, ["kalshi"], ev)
    (c,) = [e for e in ev if e["event"] == "rules_changed"]
    assert c["ref"] == "kalshi:A" and c["title"] == "Title A" and c["url"] == "https://x/A"
    assert c["old_hash"] != c["new_hash"]
    assert any(l.startswith("-") and "otherwise" in l for l in c["diff"])
    assert any(l.startswith("+") and "June 1" in l for l in c["diff"])
    assert len(store.changes(None, 10)) == 1


def _confirmed_pair(store, feeds):
    feeds["kalshi"], feeds["poly"] = [mk("kalshi", "K")], [mk("poly", "p")]
    run(store, ["kalshi", "poly"], [])
    store.db.execute("UPDATE markets SET last_seen='2000-01-01T00:00:00+00:00'")  # timestamps have 1s resolution
    store.db.commit()
    store.upsert_match("m1", "kalshi:K", "poly:p", 0.9, [])
    assert store.set_match_status("m1", "confirmed", by="me")


def test_confirmed_pair_is_demoted_when_either_side_changes(store, feeds):
    _confirmed_pair(store, feeds)
    snap = store.get_match("m1")
    feeds["poly"] = [mk("poly", "p", rules="Totally different rules.")]
    ev = []
    run(store, ["kalshi", "poly"], ev)
    (d,) = [e for e in ev if e["event"] == "pair_demoted"]
    assert d["match_id"] == "m1" and d["side"] == "other" and d["reason"] == "rules_changed"
    assert d["old_hash"] == snap["confirmed_other_hash"] and d["new_hash"] == store.get("poly:p")["rules_hash"]
    assert names(ev).index("rules_changed") < names(ev).index("pair_demoted")
    # the kalshi side changing is reported as side 'kalshi'
    feeds["kalshi"] = [mk("kalshi", "K", rules="Also different.")]
    ev = []
    run(store, ["kalshi", "poly"], ev)
    assert [e["side"] for e in ev if e["event"] == "pair_demoted"] == ["kalshi"]


def test_market_leaving_the_feed_is_closed_and_demotes_pair(store, feeds):
    _confirmed_pair(store, feeds)
    feeds["poly"] = [mk("poly", "other")]
    ev = []
    res = run(store, ["kalshi", "poly"], ev)
    closed = [e for e in ev if e["event"] == "market_closed"]
    assert [e["ref"] for e in closed] == ["poly:p"] and res["venues"]["poly"]["stale"] == 1
    (d,) = [e for e in ev if e["event"] == "pair_demoted"]
    assert d["reason"] == "closed" and d["side"] == "other"
    assert store.get("poly:p")["status"] == "stale"


def test_back_to_back_cycles_in_the_same_second_still_close_markets(store, feeds):
    feeds["poly"] = [mk("poly", "a"), mk("poly", "b")]
    run(store, ["poly"], [])
    feeds["poly"] = [mk("poly", "a")]
    ev = []
    run(store, ["poly"], ev)  # no backdating: this starts within a second of the first
    assert [e["ref"] for e in ev if e["event"] == "market_closed"] == ["poly:b"]
    # rows written with the old whole-second format still compare correctly
    store.db.execute("UPDATE markets SET last_seen='2020-01-01T00:00:00+00:00', status='active' WHERE ref='poly:a'")
    store.db.commit()
    assert store.mark_stale("poly", store.get("poly:b")["last_seen"]) == 1


def test_empty_feed_closes_nothing(store, feeds):
    feeds["poly"] = [mk("poly", "a")]
    run(store, ["poly"], [])
    feeds["poly"] = []  # outage protection: an empty feed is not "everything closed"
    ev = []
    run(store, ["poly"], ev)
    assert store.get("poly:a")["status"] != "stale" and "market_closed" not in names(ev)


def test_cycle_that_fails_while_writing_leaks_no_threads(store, feeds):
    feeds["kalshi"] = [mk("kalshi", f"K{i}") for i in range(30000)]  # many batches: workers block on the full queue
    feeds["poly"] = [mk("poly", f"p{i}") for i in range(30000)]
    before = threading.active_count()

    def boom(*a, **k):
        raise RuntimeError("database is locked")

    orig, live._announce_changes = live._announce_changes, boom
    store.upsert_markets = lambda batch, at=None: {"seen": 1, "new": 0, "changed": 1, "changes": [{"ref": "x"}]}
    try:
        for _ in range(3):
            with pytest.raises(RuntimeError):
                run(store, ["kalshi", "poly"], [])
    finally:
        live._announce_changes = orig
    assert threading.active_count() == before


def test_failing_venue_is_isolated_and_not_marked_stale(store, feeds):
    feeds["kalshi"] = [mk("kalshi", "K")]
    feeds["poly"] = [mk("poly", "p"), mk("poly", "q")]
    run(store, ["kalshi", "poly"], [])

    def broken():
        yield mk("poly", "p")
        raise RuntimeError("boom")

    feeds["poly"] = broken
    feeds["kalshi"] = [mk("kalshi", "K", rules="Edited rules.")]
    ev = []
    res = run(store, ["kalshi", "poly"], ev)
    errs = [e for e in ev if e["event"] == "error"]
    assert len(errs) == 1 and errs[0]["venue"] == "poly" and "boom" in errs[0]["error"]
    assert res["venues"]["poly"]["partial"] and "poly" in res["errors"][0]
    assert "rules_changed" in names(ev) and "cycle_done" in names(ev)  # kalshi unaffected
    assert store.get("poly:q")["status"] != "stale"  # an incomplete feed must not close markets


def test_http_factory_failure_is_an_error_event_not_a_crash(store, feeds):
    feeds["kalshi"] = [mk("kalshi", "K")]

    def bad_factory():
        raise OSError("no network")

    ev = []
    res = live.sync_cycle(store, bad_factory, ["kalshi"], ev.append)
    assert res["venues"]["kalshi"]["partial"] and any(e["event"] == "error" for e in ev)


def test_broken_consumer_does_not_kill_the_cycle(store, feeds):
    feeds["kalshi"] = [mk("kalshi", "K")]

    def bad(_ev):
        raise ValueError("consumer bug")

    assert live.sync_cycle(store, FakeHttp, ["kalshi"], bad)["venues"]["kalshi"]["seen"] == 1


def test_run_loop_survives_a_failed_cycle_and_stops(store, monkeypatch):
    calls = []

    def flaky(store_, factory, venues, on_event, stop):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("cycle blew up")
        return {}

    monkeypatch.setattr(live, "sync_cycle", flaky)
    clock, ev = FakeClock(max_waits=2), []
    live.run_loop(store, ["kalshi"], 60, ev.append, clock, FakeHttp)
    assert len(calls) == 2  # kept going after the failure, then honoured stop
    assert names(ev) == ["error"] and "blew up" in ev[0]["error"]
    assert all(0 < w <= 60 for w in clock.waits)


def test_stop_already_set_does_nothing(store, feeds):
    feeds["kalshi"] = [mk("kalshi", "K")]
    clock = FakeClock()
    clock.set()
    live.run_loop(store, ["kalshi"], 60, None, clock, FakeHttp)
    assert store.live_count("kalshi") == 0
    ev = []
    res = run(store, ["kalshi"], ev, stop=clock)  # a stopped cycle is partial: nothing is closed
    assert res["stopped"] and res["venues"]["kalshi"]["partial"] and "market_closed" not in names(ev)


def test_stop_mid_cycle_keeps_fetched_data_and_skips_stale_marking(store, feeds):
    feeds["kalshi"] = [mk("kalshi", f"K{i}") for i in range(3)]
    run(store, ["kalshi"], [])
    stop = threading.Event()

    def gen():
        yield mk("kalshi", "K0")
        stop.set()
        yield mk("kalshi", "K1")

    feeds["kalshi"] = gen
    res = run(store, ["kalshi"], [], stop)
    assert res["stopped"] and store.live_count("kalshi") == 3


# ---------------------------------------------------------------- watch_refs


@pytest.fixture
def fetches(monkeypatch):
    table: dict = {}

    def fake_fetch(http, venue, ident):
        v = table[f"{venue}:{ident}"]
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(live, "fetch_market", fake_fetch)
    return table


def test_refs_to_watch_is_confirmed_pairs_plus_watchlist(store, feeds):
    _confirmed_pair(store, feeds)
    store.watch_add("kalshi:W")
    store.upsert_match("m2", "kalshi:X", "poly:y", 0.5, [])  # candidate: not watched
    assert live.refs_to_watch(store) == ["kalshi:K", "kalshi:W", "poly:p"]


def test_watch_refs_detects_change_demotes_and_isolates_errors(store, feeds, fetches):
    _confirmed_pair(store, feeds)
    fetches["kalshi:K"] = mk("kalshi", "K")
    fetches["poly:p"] = mk("poly", "p", rules="Edited by the venue.")
    fetches["kalshi:BAD"] = RuntimeError("503")
    clock, ev = FakeClock(max_waits=2), []
    live.watch_refs(store, ["kalshi:K", "kalshi:BAD", "poly:p"], 60, ev.append, clock, concurrency=8, http_factory=FakeHttp)
    assert names(ev).count("rules_changed") == 1  # second round: already stored, no repeat
    (d,) = [e for e in ev if e["event"] == "pair_demoted"]
    assert d["match_id"] == "m1" and d["side"] == "other"
    errs = [e for e in ev if e["event"] == "error"]
    assert len(errs) == 2 and all(e["ref"] == "kalshi:BAD" for e in errs)
    beats = [e for e in ev if e["event"] == "heartbeat"]
    assert len(beats) == 2 and beats[0]["refs"] == 3 and beats[0]["errors"] == 1
    assert clock.waits and all(w <= 60 for w in clock.waits)


def test_watch_refs_runs_fetches_concurrently(store, fetches, monkeypatch):
    barrier = threading.Barrier(4, timeout=5)

    def fake_fetch(http, venue, ident):
        barrier.wait()  # only passes if 4 fetches are in flight together
        return mk(venue, ident)

    monkeypatch.setattr(live, "fetch_market", fake_fetch)
    clock = FakeClock(max_waits=1)
    refs = [f"kalshi:R{i}" for i in range(4)]
    live.watch_refs(store, refs, 60, None, clock, concurrency=4, http_factory=FakeHttp)
    assert store.live_count("kalshi") == 4


def test_watch_refs_picks_up_new_refs_each_round(store, fetches):
    fetches["kalshi:A"], fetches["kalshi:B"] = mk("kalshi", "A"), mk("kalshi", "B")
    rounds = [["kalshi:A"], ["kalshi:A", "kalshi:B"]]
    clock, ev = FakeClock(max_waits=2), []
    live.watch_refs(store, lambda: rounds.pop(0), 60, ev.append, clock, http_factory=FakeHttp)
    assert [e["refs"] for e in ev if e["event"] == "heartbeat"] == [1, 2]


# ---------------------------------------------------------------- store: confirmation snapshot + migration


def test_old_matches_table_is_migrated_in_place(tmp_path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE matches(match_id TEXT PRIMARY KEY, kalshi_ref TEXT, poly_ref TEXT, score REAL, status TEXT,"
        " differences TEXT, created_at TEXT, updated_at TEXT, UNIQUE(kalshi_ref, poly_ref));"
        "INSERT INTO matches VALUES('old1','kalshi:K','poly:p',0.9,'confirmed','[]','t','t');"
    )
    c.commit()
    c.close()
    s = Store(p)
    m = s.get_match("old1")
    assert m["status"] == "confirmed" and m["confirmed_kalshi_hash"] is None and m["confirmed_at"] is None
    Store(p).close()  # re-opening an already migrated db is fine


def test_confirm_records_hashes_and_other_statuses_clear_them(store, feeds):
    _confirmed_pair(store, feeds)
    m = store.get_match("m1")
    assert m["confirmed_kalshi_hash"] == store.get("kalshi:K")["rules_hash"]
    assert m["confirmed_other_hash"] == store.get("poly:p")["rules_hash"]
    assert m["confirmed_by"] == "me" and m["confirmed_at"]
    assert store.set_match_status("m1", "rejected")
    m = store.get_match("m1")
    assert m["confirmed_kalshi_hash"] is None and m["confirmed_by"] is None
    assert store.set_match_status("m1", "confirmed")  # old signature: by=None
    assert store.get_match("m1")["confirmed_by"] is None and store.get_match("m1")["confirmed_other_hash"]
    assert store.set_match_status("nope", "confirmed") is False and store.set_match_status("nope", "rejected") is False
    assert store.pairs_affected_by("poly:p")[0]["side"] == "other"
    assert store.pairs_affected_by("kalshi:K")[0]["side"] == "kalshi"
    assert store.pairs_affected_by("kalshi:none") == []
