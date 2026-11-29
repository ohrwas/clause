"""Local SQLite store: market snapshots, rule versions, detected changes, matches, watchlist."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import VENUES, ClauseError, Market, rules_hash
from .rules import ANALYZER_VERSION, analyze

SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_texts(hash TEXT PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS markets(
  ref TEXT PRIMARY KEY, venue TEXT NOT NULL, id TEXT NOT NULL, event_id TEXT, event_title TEXT,
  title TEXT, outcome TEXT, rules_hash TEXT, sources TEXT, close_time TEXT, status TEXT,
  category TEXT, url TEXT, yes_price REAL, volume REAL, risk_score INTEGER, flags TEXT,
  first_seen TEXT, last_seen TEXT);
CREATE INDEX IF NOT EXISTS markets_venue ON markets(venue);
CREATE INDEX IF NOT EXISTS markets_risk ON markets(risk_score);
CREATE TABLE IF NOT EXISTS rule_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, hash TEXT NOT NULL, first_seen TEXT);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT, old_hash TEXT, new_hash TEXT, detected_at TEXT);
CREATE INDEX IF NOT EXISTS rule_versions_ref ON rule_versions(ref, id);
CREATE INDEX IF NOT EXISTS changes_at ON changes(detected_at);
CREATE TABLE IF NOT EXISTS matches(
  match_id TEXT PRIMARY KEY, kalshi_ref TEXT, poly_ref TEXT, score REAL, status TEXT,
  differences TEXT, created_at TEXT, updated_at TEXT, UNIQUE(kalshi_ref, poly_ref));
CREATE TABLE IF NOT EXISTS watchlist(ref TEXT PRIMARY KEY, added_at TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def now_iso() -> str:
    """UTC timestamp with microseconds, so back-to-back syncs can't share a timestamp (mark_stale compares them).
    Older rows hold whole seconds; as strings "…:10+00:00" sorts before "…:10.5+00:00", so mixing is safe."""
    return datetime.now(timezone.utc).isoformat()


def default_db_path() -> Path:
    if os.environ.get("CLAUSE_DB"):
        return Path(os.environ["CLAUSE_DB"]).expanduser()
    return Path(os.environ.get("CLAUSE_HOME", "~/.clause")).expanduser() / "clause.db"


class Store:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path).expanduser() if path else default_db_path()
        self.db = None
        try:
            if self.path.is_dir():
                raise ClauseError(f"database path {self.path} is a directory, not a file (use --db FILE)")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=30.0)
            self.db.row_factory = sqlite3.Row
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    raise
                # filesystems without WAL support: keep the default journal
            self.db.execute("PRAGMA synchronous=NORMAL")  # safe with WAL; far fewer fsyncs during sync
            self._migrate_versions()
            self.db.executescript(SCHEMA)
            self._migrate_matches()
            if self.db.execute("SELECT 1 FROM markets LIMIT 1").fetchone() is None:
                self._set_meta("analyzer_version", str(ANALYZER_VERSION))
            self._migrate_full_sync_tracking()
        except ClauseError:
            self._abort()
            raise
        except sqlite3.Error as e:
            self._abort()
            raise ClauseError(_db_message(self.path, e)) from e
        except OSError as e:
            self._abort()
            raise ClauseError(f"can't use database path {self.path}: {e.strerror or e}") from e

    def _migrate_versions(self) -> None:
        """Old stores keyed rule_versions on (ref, hash), which lost A->B->A reverts. Rebuild as an append-only log."""
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(rule_versions)")]
        if not cols or "id" in cols:
            return
        self.db.executescript(
            "BEGIN IMMEDIATE;"
            "ALTER TABLE rule_versions RENAME TO rule_versions_old;"
            "CREATE TABLE rule_versions(id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, hash TEXT NOT NULL, first_seen TEXT);"
            "INSERT INTO rule_versions(ref, hash, first_seen) SELECT ref, hash, first_seen FROM rule_versions_old ORDER BY first_seen, rowid;"
            "DROP TABLE rule_versions_old;"
            "COMMIT;"
        )

    def _migrate_matches(self) -> None:
        """Add the confirmation-snapshot columns to matches tables created before they existed."""
        have = {r[1] for r in self.db.execute("PRAGMA table_info(matches)")}
        for col in ("confirmed_kalshi_hash", "confirmed_other_hash", "confirmed_by", "confirmed_at"):
            if col not in have:
                try:
                    self.db.execute(f"ALTER TABLE matches ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():  # another process migrated first
                        raise
        self.db.commit()

    def _abort(self) -> None:
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
            self.db = None

    def close(self) -> None:
        self._abort()

    # ---------- analyzer versioning ----------

    def _migrate_full_sync_tracking(self) -> None:
        """Databases from before full syncs were recorded: count the venues they already hold as synced, once.
        New databases start tracked and empty, so a half-finished first sync never reads as 'has data'."""
        if self.db.execute("SELECT 1 FROM meta WHERE key='full_sync_tracking'").fetchone():
            return
        for r in self.db.execute("SELECT venue, MAX(last_seen) last FROM markets GROUP BY venue").fetchall():
            self.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (f"full_sync:{r['venue']}", r["last"]))
        self._set_meta("full_sync_tracking", "1")

    def set_full_sync(self, venue: str, at: str) -> None:
        self._set_meta(f"full_sync:{venue}", at)

    def full_syncs(self) -> dict[str, str]:
        """Venue -> time of its last complete sync (every open market fetched)."""
        return {r["key"].split(":", 1)[1]: r["value"]
                for r in self.db.execute("SELECT key, value FROM meta WHERE key LIKE 'full_sync:%'")}

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))
        self.db.commit()

    def analysis_stale(self) -> bool:
        row = self.db.execute("SELECT value FROM meta WHERE key='analyzer_version'").fetchone()
        return (row["value"] if row else None) != str(ANALYZER_VERSION)

    def reanalyze(self) -> int:
        """Recompute stored risk scores/flags after the analyzer changes. Returns markets updated."""
        total, last = 0, -1
        while True:
            rows = self.db.execute(
                "SELECT m.rowid AS rid, m.ref, m.sources, t.text FROM markets m JOIN rule_texts t ON t.hash=m.rules_hash "
                "WHERE m.rowid > ? ORDER BY m.rowid LIMIT 5000",
                (last,),
            ).fetchall()
            if not rows:
                break
            updates = []
            for r in rows:
                a = analyze(r["text"].split("\n\nResolution sources: ")[0], json.loads(r["sources"] or "[]"))
                updates.append((a.score, json.dumps(a.flag_codes), r["ref"]))
            self.db.executemany("UPDATE markets SET risk_score=?, flags=? WHERE ref=?", updates)
            self.db.commit()
            total += len(updates)
            last = rows[-1]["rid"]
        self._set_meta("analyzer_version", str(ANALYZER_VERSION))
        return total

    # ---------- markets & rule versions ----------

    def upsert_markets(self, markets: Iterable[Market], at: str | None = None) -> dict:
        """Insert/refresh markets. Records a change whenever a known market's rules hash moves."""
        at = at or now_iso()
        known = {}
        stats = {"seen": 0, "new": 0, "changed": 0, "changes": []}
        batch: list[Market] = []

        def flush():
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")  # take the write lock before reading hashes: no lost updates between processes
            refs = [m.ref for m in batch]
            for i in range(0, len(refs), 900):
                chunk = refs[i : i + 900]
                q = f"SELECT ref, rules_hash FROM markets WHERE ref IN ({','.join('?' * len(chunk))})"
                known.update({r["ref"]: r["rules_hash"] for r in self.db.execute(q, chunk)})
            touched: list[tuple] = []  # unchanged markets: one executemany instead of one UPDATE each
            for m in batch:
                known[m.ref] = self._upsert_one(m, known.get(m.ref), at, stats, touched)  # a repeated ref is not a change
            if touched:
                self.db.executemany(
                    "UPDATE markets SET venue=?, id=?, event_id=?, event_title=?, title=?, outcome=?, sources=?, "
                    "close_time=?, status=?, category=?, url=?, yes_price=?, volume=?, last_seen=? WHERE ref=?",
                    touched,
                )
            self.db.commit()
            batch.clear()

        try:
            for m in markets:
                batch.append(m)
                stats["seen"] += 1
                if len(batch) >= 2000:
                    flush()
        except BaseException as e:
            # The source failed (network error, Ctrl-C...). Keep everything already read, then re-raise.
            if batch:
                try:
                    flush()
                except sqlite3.Error:
                    pass
            e.partial_stats = stats  # type: ignore[attr-defined]
            raise
        if batch:
            flush()
        return stats

    def _upsert_one(self, m: Market, old_hash: str | None, at: str, stats: dict, touched: list) -> str:
        """Write one market; returns its rules hash. Rules-unchanged markets are appended to `touched` instead."""
        text = m.full_rules
        h = rules_hash(text)
        new_rules = old_hash != h
        if new_rules:
            self.db.execute("INSERT OR IGNORE INTO rule_texts(hash, text) VALUES (?, ?)", (h, text))
            self.db.execute("INSERT INTO rule_versions(ref, hash, first_seen) VALUES (?, ?, ?)", (m.ref, h, at))
        if old_hash is None:
            stats["new"] += 1
        elif new_rules:
            stats["changed"] += 1
            self.db.execute(
                "INSERT INTO changes(ref, old_hash, new_hash, detected_at) VALUES (?, ?, ?, ?)",
                (m.ref, old_hash, h, at),
            )
            stats["changes"].append({"ref": m.ref, "title": m.title, "old_hash": old_hash, "new_hash": h})

        if old_hash == h:
            touched.append((m.venue, m.id, m.event_id, m.event_title, m.title, m.outcome, json.dumps(m.sources),
                            m.close_time, m.status, m.category, m.url, m.yes_price, m.volume, at, m.ref))
            return h
        cols = dict(
            ref=m.ref, venue=m.venue, id=m.id, event_id=m.event_id, event_title=m.event_title,
            title=m.title, outcome=m.outcome, rules_hash=h, sources=json.dumps(m.sources),
            close_time=m.close_time, status=m.status, category=m.category, url=m.url,
            yes_price=m.yes_price, volume=m.volume, last_seen=at,
        )
        a = analyze(m.rules, m.sources)
        cols["risk_score"] = a.score
        cols["flags"] = json.dumps(a.flag_codes)
        if old_hash is None:
            cols["first_seen"] = at
            keys = list(cols)
            self.db.execute(
                f"INSERT INTO markets({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                [cols[k] for k in keys],
            )
        else:
            keys = [k for k in cols if k != "ref"]
            self.db.execute(
                f"UPDATE markets SET {','.join(k + '=?' for k in keys)} WHERE ref=?",
                [cols[k] for k in keys] + [m.ref],
            )
        return h

    def get(self, ref: str) -> dict | None:
        row = self.db.execute(
            "SELECT m.*, t.text AS full_rules FROM markets m LEFT JOIN rule_texts t ON t.hash=m.rules_hash WHERE m.ref=?",
            (ref,),
        ).fetchone()
        return _row(row)

    def versions(self, ref: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT v.hash, v.first_seen, t.text FROM rule_versions v JOIN rule_texts t ON t.hash=v.hash "
            "WHERE v.ref=? ORDER BY v.id",
            (ref,),
        )
        return [dict(r) for r in rows]

    def rule_text(self, hash_: str | None) -> str:
        row = self.db.execute("SELECT text FROM rule_texts WHERE hash=?", (hash_,)).fetchone()
        return row["text"] if row else ""

    def mark_stale(self, venue: str, before: str) -> int:
        """After a COMPLETE sync (never after a failed or empty feed: a venue outage must not close every market): markets of this venue not seen since `before` have left the open feed."""
        cur = self.db.execute(
            "UPDATE markets SET status='stale' WHERE venue=? AND last_seen < ? AND COALESCE(status,'') != 'stale'",
            (venue, before),
        )
        self.db.commit()
        return cur.rowcount

    def prune(self, days: int = 30) -> dict:
        """Delete markets that closed (left the open feed) more than `days` ago, with their rule history, changes,
        watchlist entries and pairs, plus rules text nothing points to any more. Keeps the database from growing
        forever. Open markets and everything recent are never touched."""
        if days < 1:
            raise ValueError("days must be 1 or more")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        old = "SELECT ref FROM markets WHERE COALESCE(status,'') IN ('stale','closed') AND last_seen < ?"
        with self.db:
            n = {
                "matches": self.db.execute(f"DELETE FROM matches WHERE kalshi_ref IN ({old}) OR poly_ref IN ({old})",
                                           (cutoff, cutoff)).rowcount,
                "rule_versions": self.db.execute(f"DELETE FROM rule_versions WHERE ref IN ({old})", (cutoff,)).rowcount,
                "changes": self.db.execute(f"DELETE FROM changes WHERE ref IN ({old})", (cutoff,)).rowcount,
                "watchlist": self.db.execute(f"DELETE FROM watchlist WHERE ref IN ({old})", (cutoff,)).rowcount,
                "markets": self.db.execute(
                    "DELETE FROM markets WHERE COALESCE(status,'') IN ('stale','closed') AND last_seen < ?", (cutoff,)
                ).rowcount,
            }
            n["rule_texts"] = self.db.execute(
                "DELETE FROM rule_texts WHERE hash NOT IN (SELECT rules_hash FROM markets WHERE rules_hash IS NOT NULL) "
                "AND hash NOT IN (SELECT hash FROM rule_versions) "
                "AND hash NOT IN (SELECT old_hash FROM changes WHERE old_hash IS NOT NULL) "
                "AND hash NOT IN (SELECT new_hash FROM changes WHERE new_hash IS NOT NULL)"
            ).rowcount
            self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_prune', ?)", (now_iso(),))
        return n

    def prune_due(self, every_hours: int = 24) -> bool:
        row = self.db.execute("SELECT value FROM meta WHERE key='last_prune'").fetchone()
        if not row:
            return True
        try:
            last = datetime.fromisoformat(row["value"])
        except ValueError:
            return True
        return datetime.now(timezone.utc) - last > timedelta(hours=every_hours)

    def closing_refs(self, venue: str, before: str) -> list[dict]:
        """Markets mark_stale(venue, before) is about to hide: [{ref, title, url}]. Call it first."""
        rows = self.db.execute(
            "SELECT ref, title, url FROM markets WHERE venue=? AND last_seen < ? AND COALESCE(status,'') != 'stale'",
            (venue, before),
        )
        return [dict(r) for r in rows]

    def live_count(self, venue: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM markets WHERE venue=? AND COALESCE(status,'') != 'stale'", (venue,)
        ).fetchone()[0]

    def search(self, query: str, venue: str | None = None, limit: int = 20) -> list[dict]:
        sql = (
            "SELECT * FROM markets WHERE (title LIKE ? ESCAPE '\\' OR event_title LIKE ? ESCAPE '\\' "
            "OR outcome LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')"
        )
        args: list = [f"%{_like(query)}%"] * 4
        if venue:
            sql += " AND venue=?"
            args.append(venue)
        sql += " AND COALESCE(status,'') != 'stale' ORDER BY COALESCE(volume,0) DESC LIMIT ?"
        args.append(limit)
        return [_row(r) for r in self.db.execute(sql, args)]

    def flagged(
        self, venue: str | None, min_score: int, flag: str | None, query: str | None, limit: int
    ) -> list[dict]:
        sql = "SELECT * FROM markets WHERE risk_score >= ?"
        args: list = [min_score]
        if venue:
            sql += " AND venue=?"
            args.append(venue)
        if flag:
            sql += " AND flags LIKE ? ESCAPE '\\'"
            args.append(f'%"{_like(flag.upper())}"%')
        if query:
            sql += " AND (title LIKE ? ESCAPE '\\' OR event_title LIKE ? ESCAPE '\\')"
            args += [f"%{_like(query)}%"] * 2
        sql += " AND COALESCE(status,'') != 'stale' ORDER BY COALESCE(volume,0) DESC LIMIT ?"
        args.append(limit)
        return [_row(r) for r in self.db.execute(sql, args)]

    def changes(self, since: str | None, limit: int) -> list[dict]:
        sql = (
            "SELECT c.*, m.title, m.venue, m.url FROM changes c LEFT JOIN markets m ON m.ref=c.ref"
            + (" WHERE c.detected_at >= ?" if since else "")
            + " ORDER BY c.detected_at DESC, c.id DESC LIMIT ?"
        )
        args = ([since] if since else []) + [limit]
        return [dict(r) for r in self.db.execute(sql, args)]

    def all_markets(self, venue: str) -> list[dict]:
        cols = "ref, venue, id, event_id, event_title, title, outcome, close_time, status, category, url, yes_price, volume"
        sql = f"SELECT {cols} FROM markets WHERE venue=? AND COALESCE(status,'') != 'stale'"
        return [_row(r) for r in self.db.execute(sql, (venue,))]

    def counts(self) -> dict:
        out = {v: 0 for v in VENUES}
        for r in self.db.execute("SELECT venue, COUNT(*) n FROM markets GROUP BY venue"):
            out[r["venue"]] = r["n"]
        out["changes"] = self.db.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        out["matches"] = self.db.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
        return out

    # ---------- watchlist ----------

    def watch_add(self, ref: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO watchlist(ref, added_at) VALUES (?, ?)", (ref, now_iso()))
        self.db.commit()

    def watch_remove(self, ref: str) -> bool:
        cur = self.db.execute("DELETE FROM watchlist WHERE ref=?", (ref,))
        self.db.commit()
        return cur.rowcount > 0

    def watch_list(self) -> list[str]:
        return [r["ref"] for r in self.db.execute("SELECT ref FROM watchlist ORDER BY added_at")]

    # ---------- matches ----------

    def upsert_match(self, match_id: str, kalshi_ref: str, poly_ref: str, score: float, differences: list) -> None:
        at = now_iso()
        old = self.db.execute(
            "SELECT match_id FROM matches WHERE kalshi_ref=? AND poly_ref=?", (kalshi_ref, poly_ref)
        ).fetchone()
        if old and old["match_id"] != match_id:  # id scheme changed: re-key the row, keep its label
            self.db.execute(
                "UPDATE matches SET match_id=?, score=?, differences=?, updated_at=? WHERE kalshi_ref=? AND poly_ref=?",
                (match_id, score, json.dumps(differences), at, kalshi_ref, poly_ref),
            )
            return
        self.db.execute(
            "INSERT INTO matches(match_id, kalshi_ref, poly_ref, score, status, differences, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'candidate', ?, ?, ?) "
            "ON CONFLICT(match_id) DO UPDATE SET score=excluded.score, differences=excluded.differences, "
            "updated_at=excluded.updated_at",
            (match_id, kalshi_ref, poly_ref, score, json.dumps(differences), at, at),
        )

    def clear_candidates(self) -> None:
        """Remove unlabeled pairs; confirmed/rejected labels are kept."""
        self.db.execute("DELETE FROM matches WHERE status='candidate'")

    def commit(self) -> None:
        self.db.commit()

    def set_match_status(self, match_id: str, status: str, by: str | None = None) -> bool:
        """Label a pair. Confirming snapshots both markets' current rules hashes (and who/when), so a later
        rule change on either side is detectable; any other status clears the snapshot."""
        at = now_iso()
        snap = (None, None, None, None)
        if status == "confirmed":
            row = self.db.execute("SELECT kalshi_ref, poly_ref FROM matches WHERE match_id=?", (match_id,)).fetchone()
            if row is None:
                return False
            h = {r["ref"]: r["rules_hash"] for r in self.db.execute(
                "SELECT ref, rules_hash FROM markets WHERE ref IN (?, ?)", (row["kalshi_ref"], row["poly_ref"]))}
            snap = (h.get(row["kalshi_ref"]), h.get(row["poly_ref"]), by, at)
        cur = self.db.execute(
            "UPDATE matches SET status=?, updated_at=?, confirmed_kalshi_hash=?, confirmed_other_hash=?, "
            "confirmed_by=?, confirmed_at=? WHERE match_id=?",
            (status, at, *snap, match_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def pairs_affected_by(self, ref: str) -> list[dict]:
        """Confirmed pairs that contain `ref`, with the hash recorded at confirmation and the current one.

        [{match_id, side ('kalshi'|'other'), ref, kalshi_ref, other_ref, confirmed_hash, current_hash, stale}]
        """
        rows = self.db.execute(
            "SELECT match_id, kalshi_ref, poly_ref, confirmed_kalshi_hash, confirmed_other_hash FROM matches "
            "WHERE status='confirmed' AND (kalshi_ref=? OR poly_ref=?)", (ref, ref)
        ).fetchall()
        cur = self.db.execute("SELECT rules_hash, status FROM markets WHERE ref=?", (ref,)).fetchone()
        out = []
        for r in rows:
            k = r["kalshi_ref"] == ref
            out.append({
                "match_id": r["match_id"], "side": "kalshi" if k else "other", "ref": ref,
                "kalshi_ref": r["kalshi_ref"], "other_ref": r["poly_ref"],
                "confirmed_hash": r["confirmed_kalshi_hash" if k else "confirmed_other_hash"],
                "current_hash": cur["rules_hash"] if cur else None,
                "stale": bool(cur and cur["status"] == "stale"),
            })
        return out

    def confirmed_refs(self) -> list[str]:
        """Every market that is on either side of a confirmed pair."""
        rows = self.db.execute("SELECT kalshi_ref, poly_ref FROM matches WHERE status='confirmed'")
        return sorted({ref for r in rows for ref in (r["kalshi_ref"], r["poly_ref"])})

    def get_match(self, match_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM matches WHERE match_id=?", (match_id,)).fetchone()
        return _match_row(r) if r else None

    def list_matches(self, status: str | None, differ_only: bool, min_score: float, limit: int) -> list[dict]:
        sql = "SELECT * FROM matches WHERE score >= ?"
        args: list = [min_score]
        if status:
            sql += " AND status=?"
            args.append(status)
        if differ_only:
            sql += " AND differences != '[]'"
        sql += " ORDER BY score DESC LIMIT ?"
        args.append(limit)
        return [_match_row(r) for r in self.db.execute(sql, args)]


def _row(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for k in ("sources", "flags"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k])
    return d


def _match_row(row) -> dict:
    d = dict(row)
    d["differences"] = json.loads(d["differences"] or "[]")
    return d


def _like(text: str) -> str:
    """Escape LIKE wildcards so user text is matched literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _db_message(path: Path, e: sqlite3.Error) -> str:
    msg = str(e).lower()
    if "locked" in msg or "busy" in msg:
        return f"database {path} is locked by another clause process; wait for it to finish and retry"
    if "not a database" in msg or "malformed" in msg or "corrupt" in msg:
        return f"database {path} is corrupt or not a SQLite file; move it aside or pass a different --db"
    if "readonly" in msg or "read-only" in msg:
        return f"database {path} is read-only; check file permissions"
    if "unable to open" in msg:
        return f"can't open database {path}; check that the folder exists and is writable"
    if "disk" in msg and "full" in msg:
        return f"disk is full while writing {path}"
    return f"database error on {path}: {e}"
