"""The database must not grow forever: markets closed 30+ days ago are pruned (daily during sync, or `clause prune`)."""

import sqlite3
from datetime import datetime, timedelta, timezone

from clause.models import Market
from clause.store import Store


def mk(mid, rules="Resolves Yes if X by June 1, 2026. Source: https://ap.org", venue="poly"):
    return Market(venue=venue, id=mid, event_id="ev", event_title="E", title=f"Will {mid}?", outcome=None, rules=rules)


def age(db_path, ref, days, status="stale"):
    old = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    con = sqlite3.connect(db_path)
    con.execute("UPDATE markets SET last_seen=?, status=? WHERE ref=?", (old, status, ref))
    con.commit()
    con.close()


def test_prune_deletes_only_old_closed_markets_and_their_debris(tmp_path):
    p = tmp_path / "t.db"
    s = Store(p)
    s.upsert_markets([mk("old"), mk("recent"), mk("open"), mk("k", venue="kalshi")])
    s.upsert_markets([mk("old", rules="Edited rules. Source: https://ap.org")])  # history + a change record
    s.upsert_match("m1", "kalshi:k", "poly:old", 0.9, [])
    s.commit()
    s.watch_add("poly:old")
    age(p, "poly:old", 45)
    age(p, "poly:recent", 5)  # closed, but recently: kept
    n = Store(p).prune(30)
    assert n["markets"] == 1 and n["matches"] == 1 and n["changes"] == 1 and n["watchlist"] == 1 and n["rule_texts"] >= 1
    s = Store(p)
    assert s.get("poly:old") is None and s.get("poly:recent") and s.get("poly:open") and s.get("kalshi:k")
    assert s.versions("poly:old") == [] and s.changes(None, 10) == [] and s.watch_list() == []


def test_prune_never_touches_open_markets_however_old(tmp_path):
    p = tmp_path / "t.db"
    s = Store(p)
    s.upsert_markets([mk("ancient-but-open")])
    age(p, "poly:ancient-but-open", 400, status="active")
    assert Store(p).prune(30)["markets"] == 0


def test_prune_runs_at_most_daily(tmp_path):
    s = Store(tmp_path / "t.db")
    assert s.prune_due()
    s.prune(30)
    assert not s.prune_due()


def test_prune_cli(cli, venues):
    cli("sync", expect=0)
    j = cli("prune", "--days", "30", "--json", expect=0).json()
    assert j["schema_version"] == 1 and j["markets"] == 0
    assert cli("prune", "--days", "0", "--json").exit_code == 1


def test_sync_prunes_automatically(cli, venues, db):
    cli("sync", expect=0)
    age(db, "kalshi:KXBTC-26DEC31-T100000", 60)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM meta WHERE key='last_prune'")
    con.commit()
    con.close()
    venues.kalshi_events = []  # it has also left the feed
    cli("sync", expect=None)
    assert Store(db).get("kalshi:KXBTC-26DEC31-T100000") is None
