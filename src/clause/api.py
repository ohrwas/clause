"""Python API. The CLI (`--json`) and the MCP server are thin wrappers around this module, so all three agree.

    from clause import Clause
    c = Clause()                       # default DB (~/.clause/clause.db) or $CLAUSE_DB
    c.check("kalshi:T", "polyus:slug") # {"verdict": "SAFE" | "NOT_SAFE", "reasons": [...], ...}

Every method returns a plain dict identical to the matching CLI `--json` output
(`schema_version` included; lists are wrapped as {"items": [...]}) and raises `ClauseError` for user errors.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import SCHEMA_VERSION, __version__
from . import match as match_mod
from .diff import compare as compare_rules
from .http import Http
from .models import VENUES, ClauseError, parse_ref, parse_venue
from .rules import analyze
from .store import Store, _db_message, default_db_path, now_iso
from .venues import fetch_market, iter_markets

TIERS = ("tradeable", "strict", "review", "all")
AGENTS = ("claude", "codex", "cursor")
PRICE_NOTICE = ("Prices and gap are snapshot quotes (last trade, or bid/ask mid) from the last sync, not live order "
                "books, and ignore fees. Check each venue's current bid/ask and size before trading.")
FRESH_SECONDS = 600  # a pair is only tradeable/SAFE while both markets were synced within this many seconds
# (background sync runs every 5 minutes by default, plus ~45 s per cycle: 10 minutes leaves a safe margin)
MAX_LIMIT = 200  # most rows `pairs` (and each MCP tool) returns in one call
SCAN_ROWS = 5000  # `pairs` tiers other than tradeable look at the best-scoring matches only


# ------------------------------------------------------------------ helpers shared with the CLI


def envelope(data):
    """Wrap output for --json: lists become {"items": [...]}, objects gain schema_version."""
    if isinstance(data, list):
        return {"schema_version": SCHEMA_VERSION, "items": data}
    if isinstance(data, dict) and "schema_version" not in data:
        return {"schema_version": SCHEMA_VERSION, **data}
    return data


def describe(e: BaseException, db=None) -> str:
    """One-line, user-facing description of an exception (no traceback)."""
    if isinstance(e, httpx.HTTPStatusError):
        code, host = e.response.status_code, e.request.url.host
        if code == 404:
            return f"not found on {host} (HTTP 404)"
        if code == 429:
            return f"{host} is rate-limiting requests (HTTP 429); try again in a minute"
        if code >= 500:
            return f"{host} had a server error (HTTP {code}); try again later"
        return f"{host} returned HTTP {code}"
    if isinstance(e, httpx.TimeoutException):
        return "timed out waiting for the venue; check your connection or try again"
    if isinstance(e, httpx.RequestError):
        return f"network error: {e or type(e).__name__}"
    if isinstance(e, sqlite3.Error):
        return _db_message(Path(db or default_db_path()), e)
    if isinstance(e, ValueError):  # ClauseError, VenueError, bad JSON
        return str(e)
    if isinstance(e, OSError):
        name = f" ({e.filename})" if e.filename else ""
        return f"{e.strerror or e}{name}"
    return f"unexpected error ({type(e).__name__}: {e})"


def split_rules(full: str | None) -> str:
    return (full or "").split("\n\nResolution sources: ")[0]


def title_of(m: dict) -> str:
    parts = [m.get("event_title"), m.get("title")]
    if m.get("outcome") and m.get("outcome") not in (m.get("title") or ""):
        parts.append(f"[{m['outcome']}]")
    seen, out_parts = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out_parts.append(p)
    return " — ".join(out_parts)


def parse_since(since: str | None) -> str | None:
    """'24h' / '7d' / '2w' or an ISO date/time -> UTC ISO string. Raises ClauseError."""
    if since is None:
        return None
    text = since.strip()
    m = re.fullmatch(r"(\d+)\s*([hdw])", text, re.IGNORECASE)
    try:
        if m:
            n, unit = int(m.group(1)), m.group(2).lower()
            delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]
            when = datetime.now(timezone.utc) - delta
        else:
            when = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            when = when.astimezone(timezone.utc)
        return when.replace(microsecond=0).isoformat()
    except (ValueError, OverflowError):
        raise ClauseError(f"invalid --since '{since}' (use 24h, 7d, 2w or an ISO date like 2026-11-01)") from None


def load(ref: str, live: bool, store: Store, http: Http | None = None) -> tuple[dict, dict | None]:
    """Return (market dict with 'rules', change-stats or None). Fetches live when asked or not cached."""
    venue, ident = parse_ref(ref)
    key = f"{venue}:{ident}"
    if not live:
        row = store.get(key)
        if row:
            row["rules"] = split_rules(row.get("full_rules"))
            return row, None
    hint = "" if has_data(store) else " (No local data yet. Run: clause sync)"
    try:
        m = fetch_market(http or Http(), venue, ident)
    except ClauseError as e:
        raise ClauseError(f"{e}{hint}") from e
    except Exception as e:  # anything the venue can throw at us: report it, don't crash
        raise ClauseError(f"{ref}: {describe(e)}{hint}") from e
    stats = store.upsert_markets([m])
    d = m.to_dict()
    d["full_rules"] = m.full_rules
    return d, stats


def has_data(store: Store) -> bool:
    """True once a full sync has loaded a venue. A few markets fetched one at a time by `check`/`rules` don't count:
    pairs/search/flags would look empty and the user needs to be told to run `clause sync`."""
    if store.full_syncs():
        return True
    row = store.db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM markets LIMIT 10001)").fetchone()
    return row[0] > 10000  # databases synced before full syncs were recorded


def data_status(store: Store, running: bool = False, started: bool = False) -> dict:
    """How fresh is the local data? Markets and last sync time per venue, plus whether background syncing runs."""
    now = datetime.now(timezone.utc)
    venues = {}
    for r in store.db.execute("SELECT venue, COUNT(*) n, MAX(last_seen) last FROM markets WHERE status != 'stale' GROUP BY venue"):
        last = _parse_iso(r["last"])
        age = int((now - last).total_seconds()) if last else None
        venues[r["venue"]] = {"markets": r["n"], "last_synced": r["last"], "age_seconds": age,
                              "fresh": age is not None and age <= FRESH_SECONDS}
    done = store.full_syncs()
    loading = [v for v in VENUES if v not in done]
    for v, x in venues.items():
        x["complete"] = v in done
    fresh = not loading and all(v["fresh"] for v in venues.values())
    if not venues or loading:
        msg = ("First sync in progress (about 5 minutes); check and rules work already." if running
               else "No full sync yet. Run `clause sync` once (about 5 minutes).")
        if venues and loading:
            msg += f" Still loading: {', '.join(loading)}."
    elif fresh:
        msg = "Data is fresh."
    else:
        msg = "Data is older than 10 minutes. " + ("Background sync is refreshing it." if running else "Run `clause sync`.")
    return envelope({"background_sync": running, "started_now": started, "fresh": fresh, "venues": venues,
                     "message": msg, "db": str(store.path)})


def _parse_iso(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


EMPTY_HINT = "No data yet. Run this one command first: clause sync"


def rules_payload(m: dict, text: bool = True, analysis=None) -> dict:
    a = analysis or analyze(m["rules"], m.get("sources"))
    data = {
        "ref": m["ref"], "title": title_of(m), "url": m.get("url"), "close_time": m.get("close_time"),
        "status": m.get("status"), "yes_price": m.get("yes_price"), "volume": m.get("volume"),
        "sources": m.get("sources"), "analysis": a.to_dict(),
    }
    if text:
        data["rules"] = m["rules"]
    return envelope(data)


def compare_payload(a: dict, b: dict, text: bool = False) -> dict:
    from .diff import version_diff

    diffs = compare_rules(a, b)
    data = {
        "a": {"ref": a["ref"], "title": title_of(a), "close_time": a.get("close_time"), "url": a.get("url")},
        "b": {"ref": b["ref"], "title": title_of(b), "close_time": b.get("close_time"), "url": b.get("url")},
        "rules_differ": bool(diffs),
        "differences": diffs,
    }
    if text:
        data["text_diff"] = version_diff(a["rules"], b["rules"], a["ref"], b["ref"])
    return envelope(data)


def _age_s(m: dict, now: datetime) -> int | None:
    """Seconds since this market's price/rules were last refreshed from the venue."""
    try:
        seen = datetime.fromisoformat((m.get("last_seen") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((now - seen).total_seconds()))


def _side(m: dict | None, ref: str, now: datetime) -> dict:
    m = m or {}
    return {
        "ref": ref, "venue": ref.partition(":")[0], "title": title_of(m) if m else None, "close_time": m.get("close_time"),
        "status": m.get("status"), "yes_price": m.get("yes_price"), "price_age_s": _age_s(m, now) if m else None, "url": m.get("url"),
    }


def _prep(store: Store, ref: str) -> dict:
    """The stored market with its current rules text (what diff/classify need)."""
    m = store.get(ref) or {}
    if m:
        m["rules"] = split_rules(m.get("full_rules"))
    return m


def assess(row: dict, k: dict, o: dict, now: datetime, check_fresh: bool = True) -> dict:
    """The single decision for a pair, always from the CURRENT stored rules (never the differences saved at match time).

    Returns {tier: tradeable|strict|review|rejected, reasons, differences}. 'strict' = passes every automatic gate but
    nobody has confirmed it. Anything stale (older than FRESH_SECONDS), closed or changed since confirmation is review.
    """
    diffs = compare_rules(k, o)
    c = match_mod.classify(row, k, o, diffs)
    auto = match_mod.auto_tier(row, k, o, diffs)
    reasons, tier = list(c["reasons"]), c["tier"]
    for name, m in (("kalshi", k), ("other", o)):
        age = _age_s(m, now) if check_fresh else None
        if age is not None and age > FRESH_SECONDS:
            reasons.append(f"stale data: {name} last synced {age // 60} min ago; run clause sync or keep sync --loop running")
    open_ok = all((m.get("status") or "").lower() in match_mod.OPEN_STATUSES for m in (k, o))
    stale = any("stale data" in r for r in reasons)
    if tier == "tradeable" and stale:
        tier = "review"
    elif tier == "candidate":
        tier = "review"
    if tier == "review" and row.get("status") != "confirmed" and auto["tier"] == "strict" and open_ok and not stale:
        tier, reasons = "strict", ["unconfirmed: strict auto-match only"]
    return {"tier": tier, "reasons": reasons, "differences": diffs}


def _pair_item(store: Store, row: dict, now: datetime) -> dict:
    k, o = _prep(store, row["kalshi_ref"]), _prep(store, row["poly_ref"])
    a = assess(row, k, o, now)
    kp, op = k.get("yes_price"), o.get("yes_price")
    return {
        "match_id": row["match_id"], "tier": a["tier"], "reasons": a["reasons"], "status": row["status"],
        "score": row["score"], "kalshi": _side(k, row["kalshi_ref"], now), "other": _side(o, row["poly_ref"], now),
        "gap": round(abs(kp - op), 4) if isinstance(kp, (int, float)) and isinstance(op, (int, float)) else None,
        "differences": a["differences"],
    }


def confirm_token(k: dict, o: dict) -> str:
    """Fingerprint of both sides' current rules: first 8 chars of each hash."""
    return f"{(k.get('rules_hash') or '')[:8]}:{(o.get('rules_hash') or '')[:8]}"


def match_view(store: Store, r: dict, fresh: bool = False) -> dict:
    """One match for display. fresh=True recomputes the differences from the current rules and adds the confirm token."""
    k, p = (_prep(store, r["kalshi_ref"]), _prep(store, r["poly_ref"])) if fresh else (store.get(r["kalshi_ref"]) or {}, store.get(r["poly_ref"]) or {})
    diffs = compare_rules(k, p) if fresh and k and p else r["differences"]

    def side(ref, m):
        return {"ref": ref, "venue": ref.partition(":")[0], "title": title_of(m) if m else None, "close_time": m.get("close_time"),
                "yes_price": m.get("yes_price"), "url": m.get("url")}

    view = {
        "match_id": r["match_id"], "status": r["status"], "score": r["score"],
        "rules_differ": bool(diffs), "differences": diffs,
        "kalshi": side(r["kalshi_ref"], k), "poly": side(r["poly_ref"], p),  # "poly" holds the other venue (poly: or polyus:)
        **({"confirmed_by": r.get("confirmed_by"), "confirmed_at": r.get("confirmed_at"),
            "confirmed_kalshi_hash": r.get("confirmed_kalshi_hash"), "confirmed_other_hash": r.get("confirmed_other_hash")}
           if r.get("confirmed_at") or r.get("confirmed_by") else {}),
    }
    if fresh:
        view["confirm_token"] = confirm_token(k, p)
    return view


def confirm_match(store: Store, mid: str, by: str | None = None, expect: str | None = None) -> None:
    """Confirm a pair. Refuses if today's rules show a high/medium difference, or if --expect no longer matches."""
    r = store.get_match(mid)
    if not r:
        raise ClauseError(f"no match {mid}")
    k, o = _prep(store, r["kalshi_ref"]), _prep(store, r["poly_ref"])
    if not k or not o:
        raise ClauseError(f"can't confirm {mid}: one of the markets is not in the local snapshot (run clause sync)")
    if expect and expect != confirm_token(k, o):
        raise ClauseError(f"rules changed since you looked (expected {expect}, now {confirm_token(k, o)}); re-run `clause match show {mid}`")
    bad = [f"{d['code']}: {d['message']}" for d in compare_rules(k, o) if d["severity"] in ("high", "medium")]
    if bad:
        raise ClauseError(f"refusing to confirm {mid}: " + "; ".join(bad))
    if not (store.set_match_status(mid, "confirmed", by=by) if by else store.set_match_status(mid, "confirmed")):
        raise ClauseError(f"no match {mid}")


def import_confirmations(store: Store, source: str, http: Http | None = None) -> dict:
    """Import confirmed pairs from a `clause match export` file or URL (a team's or the community's registry).

    A pair is accepted only if BOTH markets' rules today are byte-for-byte what the confirmer saw (same hashes) and
    today's rules show no high/medium difference; anything else is skipped with the reason. Markets missing locally
    are fetched live, so this works without a full sync."""
    try:
        if re.match(r"https?://", source):
            data = (http or Http()).get_json(source)
        else:
            data = json.loads(Path(source).expanduser().read_text())
    except (OSError, ValueError, httpx.HTTPError) as e:
        raise ClauseError(f"can't read {source}: {describe(e)}") from e
    entries = data.get("matches") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ClauseError(f"{source} is not a clause registry (expected {{\"matches\": [...]}} from `clause match export`)")
    imported, skipped = [], []
    for e in entries:
        try:
            kref, oref = e["kalshi"]["ref"], e["poly"]["ref"]
            ck, co = e.get("confirmed_kalshi_hash"), e.get("confirmed_other_hash")
        except (KeyError, TypeError):
            skipped.append({"entry": str(e)[:80], "reason": "malformed entry"})
            continue
        if e.get("status") != "confirmed" or not ck or not co:
            continue  # only vouched-for pairs with a rules snapshot travel
        pair = f"{kref} <-> {oref}"
        try:
            k, _ = load(kref, False, store, http)
            o, _ = load(oref, False, store, http)
        except ClauseError as err:
            skipped.append({"pair": pair, "reason": str(err)})
            continue
        k, o = _prep(store, k["ref"]) or k, _prep(store, o["ref"]) or o
        if k.get("rules_hash") != ck or o.get("rules_hash") != co:
            skipped.append({"pair": pair, "reason": "rules changed since it was confirmed"})
            continue
        diffs = compare_rules(k, o)
        bad = [d["code"] for d in diffs if d["severity"] in ("high", "medium")]
        if bad:
            skipped.append({"pair": pair, "reason": "material differences today: " + ", ".join(bad)})
            continue
        mid = match_mod.match_id(kref, oref)
        store.upsert_match(mid, kref, oref, float(e.get("score") or match_mod.GAME_SCORE), diffs)
        store.commit()
        store.set_match_status(mid, "confirmed", by=f"{e.get('confirmed_by') or 'unknown'} (imported)")
        imported.append(mid)
    return {"imported": len(imported), "match_ids": imported, "skipped": skipped}


def _sync_capped(store: Store, http: Http, v: str, max_events, on_progress=None, on_warn=None) -> dict:
    """Quick capped sync of one venue (--max-events, for tests). Never marks anything stale."""
    t0, counter, skipped = time.time(), {"n": 0}, []

    def counted(it):
        for m in it:
            counter["n"] += 1
            if on_progress and counter["n"] % 5000 == 0:
                on_progress(v, counter["n"])
            yield m

    try:
        stats = store.upsert_markets(counted(iter_markets(http, v, max_events=max_events, on_skip=skipped.append)))
    except (Exception, KeyboardInterrupt) as e:
        stats = getattr(e, "partial_stats", None)
        if stats is None or isinstance(e, sqlite3.Error):
            raise
        stats["partial"] = True
        stats["error"] = "interrupted" if isinstance(e, KeyboardInterrupt) else describe(e, store.path)
    stats["skipped"] = len(skipped)
    warn = on_warn or (lambda _m: None)
    for note in skipped[:3]:
        warn(note)
    if len(skipped) > 3:
        warn(f"… and {len(skipped) - 3} more malformed markets skipped")
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


def run_sync(store: Store, venues: list[str], max_events: int | None = None, on_warn=None, on_progress=None, on_event=None) -> dict:
    """One-shot sync -> {venue: stats}. The real work (parallel venues, outage-safe stale marking) is live.sync_cycle;
    only the quick capped --max-events variant (which never marks stale) runs sequentially here."""
    if max_events is not None:
        http, result = Http(), {}
        for v in venues:
            result[v] = _sync_capped(store, http, v, max_events, on_progress, on_warn)
            if result[v].get("error") == "interrupted":
                break
        return result
    live, changes, stop = _live(), [], threading.Event()

    def collect(ev):
        if ev.get("event") == "rules_changed":
            changes.append({k: ev.get(k) for k in ("ref", "title", "old_hash", "new_hash")})
        if on_event:
            on_event(ev)

    try:
        res = live.sync_cycle(store, Http, venues, collect, stop)["venues"]
    except KeyboardInterrupt:
        stop.set()
        return {v: {"seen": 0, "new": 0, "changed": 0, "changes": [], "skipped": 0, "seconds": 0.0, "partial": True, "error": "interrupted"} for v in venues}
    for v, st in res.items():
        st["changes"] = [c for c in changes if c["ref"].startswith(v + ":")]
        if st.get("partial") and not st.get("error"):  # outage guard: tiny feed, nothing marked stale (a warning, not a failure)
            st.pop("partial")
            if on_warn:
                on_warn(f"{v} returned far fewer markets than stored; not marking missing ones stale")
        for note in (st.get("notes") or [])[:3]:
            (on_warn or (lambda _m: None))(note)
        if st.get("skipped") and on_warn:
            on_warn(f"{st['skipped']} malformed {v} markets skipped")
    return res


# ------------------------------------------------------------------ the API


def trust_strict_default() -> bool:
    """CLAUSE_TRUST_STRICT=1: treat strict automatic matches as tradeable without a person confirming them. Off by
    default. The strict tier was 491/491 correct on labelled pairs (95% lower bound 99.2%), but it is not zero risk."""
    return os.environ.get("CLAUSE_TRUST_STRICT", "").strip().lower() in ("1", "true", "yes", "on")


TRUSTED_NOTE = "trusted strict automatic match (CLAUSE_TRUST_STRICT=1): not confirmed by a person"


class Clause:
    def __init__(self, db: str | Path | None = None, trust_strict: bool | None = None):
        self.db = db
        self._store: Store | None = None
        self.trust_strict = trust_strict_default() if trust_strict is None else trust_strict

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.db)
        return self._store

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None

    def rules(self, ref: str, live: bool = False, text: bool = True) -> dict:
        m, _ = load(ref, live, self.store)
        return rules_payload(m, text)

    def compare(self, a: str, b: str, live: bool = False, text: bool = False) -> dict:
        ma, _ = load(a, live, self.store)
        mb, _ = load(b, live, self.store)
        return compare_payload(ma, mb, text)

    def check(self, a: str, b: str, live: bool = True) -> dict:
        """SAFE only for a confirmed, tradeable pair. Fetches both markets live by default (no sync needed); if a venue
        is unreachable it falls back to the local snapshot, which then has to be fresh."""
        fallback: list[str] = []

        def get(ref: str) -> dict:
            if not live:
                return load(ref, False, self.store)[0]
            try:
                return load(ref, True, self.store)[0]
            except ClauseError as e:
                venue, ident = parse_ref(ref)
                if not self.store.get(f"{venue}:{ident}"):
                    raise
                fallback.append(f"{ref}: venue unreachable ({e}); used the local snapshot")
                return load(ref, False, self.store)[0]

        ma, mb = get(a), get(b)
        live = live and not fallback  # the freshness gate applies to snapshot data
        ka, kb = _prep(self.store, ma["ref"]) or ma, _prep(self.store, mb["ref"]) or mb  # live fetches were just stored
        now = datetime.now(timezone.utc)
        row, reasons, notes, diffs = None, [], list(fallback), compare_rules(ka, kb)
        k, o = (ka, kb) if ka["venue"] == "kalshi" else (kb, ka)
        if k["venue"] != "kalshi" or o["venue"] == "kalshi":
            reasons.append("pairs are Kalshi vs another venue; these two are not")
            tier = None
        else:
            row = self.store.get_match(match_mod.match_id(k["ref"], o["ref"]))
            if not row:
                found = match_mod.find_candidates([k], [o], min_score=0.5, top_k=1)
                row = {"status": "candidate", "score": found[0]["score"] if found else None}
            r = assess(row, k, o, now, check_fresh=not live)  # --live fetched seconds ago: no age gate
            tier, diffs = r["tier"], r["differences"]
            # SAFE means one thing everywhere: a confirmed, tradeable pair. A strict auto-match is a strong
            # candidate but has not been vouched for, registered or not.
            if tier == "strict" and self.trust_strict:
                notes.append(TRUSTED_NOTE)
            elif tier == "strict":
                if not row.get("match_id"):  # register it so the user can review and confirm it right away
                    mid = match_mod.match_id(k["ref"], o["ref"])
                    self.store.upsert_match(mid, k["ref"], o["ref"], row["score"], diffs)
                    self.store.commit()
                    row = self.store.get_match(mid) or {**row, "match_id": mid}
                reasons.append(f"unconfirmed: strong automatic match, not yet confirmed by a person. Review with "
                               f"`clause match show {row['match_id']}`, then `clause match confirm {row['match_id']} --by NAME`")
            elif tier != "tradeable":
                reasons += r["reasons"] or [f"pair is {tier}, not tradeable"]
        res = {"match_id": row.get("match_id") if row else None}
        return envelope({
            "verdict": "NOT_SAFE" if reasons else "SAFE", "safe": not reasons, "reasons": reasons, "notes": notes,
            **res, "tier": tier, "a": _side(ka, ka["ref"], now), "b": _side(kb, kb["ref"], now), "differences": diffs,
        })

    def import_confirmations(self, source: str) -> dict:
        """Import confirmed pairs from a `clause match export` file or URL. See import_confirmations()."""
        return envelope(import_confirmations(self.store, source))

    def pairs(self, tier: str = "tradeable", against: str | None = None, limit: int = 100) -> dict:
        """Kalshi <-> other-venue pairs for the given tier, best score first (at most MAX_LIMIT).

        tradeable looks at every confirmed pair; the other tiers at the SCAN_ROWS best-scoring matches."""
        if tier not in TIERS:
            raise ClauseError(f"--tier must be one of: {', '.join(TIERS)}")
        if limit < 1:
            raise ClauseError("--limit must be 1 or more")
        limit = min(limit, MAX_LIMIT)
        venue = parse_venue(against) if against else None
        if venue == "kalshi":
            raise ClauseError("--against must be a non-Kalshi venue (poly or polyus)")
        now, items = datetime.now(timezone.utc), []
        trusting = tier == "tradeable" and self.trust_strict
        if tier == "tradeable" and not trusting:
            rows = self.store.list_matches("confirmed", False, 0.0, 100_000)
        else:
            rows = self.store.list_matches(None, False, 0.0, SCAN_ROWS)
        for r in rows:
            if venue and not r["poly_ref"].startswith(venue + ":"):
                continue
            it = _pair_item(self.store, r, now)
            if trusting and it["tier"] == "strict":
                it = {**it, "tier": "tradeable", "trusted": True, "reasons": [], "notes": [TRUSTED_NOTE]}
            if tier == "all" or it["tier"] == tier:
                items.append(it)
                if len(items) >= limit:
                    break
        return {**envelope(items), "price_notice": PRICE_NOTICE}

    def search(self, query: str, venue: str | None = None, limit: int = 20) -> dict:
        if limit < 1:
            raise ClauseError("--limit must be 1 or more")
        rows = self.store.search(query, parse_venue(venue) if venue else None, limit)
        keys = ("ref", "title", "event_title", "outcome", "close_time", "yes_price", "volume", "risk_score", "flags", "url")
        return envelope([{k: r[k] for k in keys} for r in rows])

    def changes(self, since: str | None = None, limit: int = 50) -> dict:
        if limit < 1:
            raise ClauseError("--limit must be 1 or more")
        return envelope(self.store.changes(parse_since(since), limit))

    def sync(self, venues: list[str] | None = None, max_events: int | None = None) -> dict:
        if max_events is not None and max_events < 1:
            raise ClauseError("--max-events must be 1 or more")
        vs = [parse_venue(v) for v in venues] if venues else list(VENUES)
        result = run_sync(self.store, vs, max_events)
        errors = [f"{v}: {s['error']}" for v, s in result.items() if s.get("error")]
        return envelope({**result, "error": "; ".join(errors)} if errors else result)

    def watch(self, refs: list[str], interval: int = 60):
        """Generator of change events (rules_changed, pair_demoted, ...) for specific refs. Close it to stop."""
        live = _live()
        refs = ["%s:%s" % parse_ref(r) for r in refs]
        q: queue.Queue = queue.Queue()
        stop = threading.Event()

        def run():  # own Store: sqlite connections can't cross threads
            try:
                live.watch_refs(Store(self.db), refs, interval, q.put, stop)
            except Exception as e:
                q.put({"event": "error", "error": describe(e, self.db), "at": now_iso()})

        threading.Thread(target=run, daemon=True).start()
        try:
            while True:
                try:
                    yield event(q.get(timeout=0.5))
                except queue.Empty:
                    pass
        finally:
            stop.set()


def event(obj: dict) -> dict:
    """Every JSONL event carries schema_version and an ISO UTC 'at'."""
    return {"schema_version": SCHEMA_VERSION, **obj, "at": obj.get("at") or now_iso()}


def _live():
    try:
        from . import live
    except ImportError:
        raise ClauseError("live watching is not available in this build (clause.live is missing)") from None
    return live


# ------------------------------------------------------------------ connect: register `clause mcp` with an agent

try:
    import tomllib
except ImportError:  # Python 3.10: no TOML parser in the stdlib
    tomllib = None


def clause_command() -> str:
    """Absolute path of this `clause` executable, so GUI apps without ~/.local/bin on PATH can still start it."""
    found = shutil.which("clause")
    if found:
        return str(Path(found).resolve())
    exe = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    return str(exe) if exe and exe.name == "clause" and exe.exists() else "clause"


def _ours(entry, cmd: str) -> bool:
    """Is this existing `clause` entry an equivalent of what we would write?"""
    return isinstance(entry, dict) and entry.get("args") == ["mcp"] and Path(str(entry.get("command", ""))).name == "clause"


def _backup(path: Path) -> str | None:
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(path, dest)
    return str(dest)


def _write(path: Path, text: str) -> None:
    """Atomic write that keeps the file's mode and follows a symlink to its target."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)
    tmp.replace(path)


def connect(agent: str, print_only: bool = False, home: Path | None = None, force: bool = False) -> dict:
    """Register `clause mcp` with an agent. Idempotent; edits keep existing entries and back the file up first.

    A different, user-made `clause` entry is never overwritten unless force=True (Cursor only)."""
    agent = (agent or "").strip().lower()
    if agent not in AGENTS:
        raise ClauseError(f"unknown agent '{agent}' (use {', '.join(AGENTS)}; any other MCP agent: run `clause mcp` as a stdio server)")
    cmd = clause_command()
    res: dict = {"agent": agent, "printed_only": print_only}
    if agent == "claude":
        argv = ["claude", "mcp", "add", "--scope", "user", "clause", "--", cmd, "mcp"]
        res["command"] = " ".join(argv)
        if print_only:
            return envelope({**res, "action": "would_run"})
        if not shutil.which("claude"):
            raise ClauseError(f"the `claude` CLI is not on PATH; run this yourself: {res['command']}")
        p = subprocess.run(argv, capture_output=True, text=True)
        said = (p.stdout + p.stderr).strip()
        if p.returncode and "already exists" not in said:
            raise ClauseError(f"`{res['command']}` failed: {said or p.returncode}")
        return envelope({**res, "action": "unchanged" if p.returncode else "added"})
    if agent == "codex":
        path = (home / ".codex" if home else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")) / "config.toml"
        block = f"[mcp_servers.clause]\ncommand = {json.dumps(cmd)}\nargs = [\"mcp\"]\n"
        res.update(path=str(path), config=block)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if tomllib is None:
            raise ClauseError(f"this Python can't parse TOML safely; add this to {path} by hand:\n{block}")
        try:
            existing = tomllib.loads(text).get("mcp_servers", {})
        except tomllib.TOMLDecodeError as e:
            raise ClauseError(f"{path} is not valid TOML ({e}); fix it, then re-run") from None
        if isinstance(existing, dict) and "clause" in existing:
            return envelope({**res, "action": "unchanged" if _ours(existing["clause"], cmd) else "exists_custom"})
        new = text + ("\n" if text and not text.endswith("\n\n") else "") + block
        try:
            ok = tomllib.loads(new)["mcp_servers"]["clause"]["args"] == ["mcp"]
        except (tomllib.TOMLDecodeError, KeyError, TypeError):
            ok = False
        if not ok:
            raise ClauseError(f"can't add the clause entry to {path} without breaking it; add this by hand:\n{block}")
        if print_only:
            return envelope({**res, "action": "would_add"})
        res["backup"] = _backup(path)
        _write(path, new)
        return envelope({**res, "action": "added"})
    path = (home or Path.home()) / ".cursor" / "mcp.json"
    entry = {"command": cmd, "args": ["mcp"]}
    res.update(path=str(path), config=json.dumps({"mcpServers": {"clause": entry}}, indent=2))
    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
        cfg = json.loads(raw) if raw.strip() else {}
        servers = cfg.get("mcpServers", {}) if isinstance(cfg, dict) else None
        if not isinstance(servers, dict):
            raise ValueError("expected an object with an \"mcpServers\" object")
    except ValueError as e:
        raise ClauseError(f"{path} is not valid JSON for Cursor ({e}); fix or move it, then re-run") from None
    if "clause" in servers and not force:
        return envelope({**res, "action": "unchanged" if _ours(servers["clause"], cmd) else "exists_custom"})
    if servers.get("clause") == entry:
        return envelope({**res, "action": "unchanged"})
    action = "updated" if "clause" in servers else "added"
    if print_only:
        return envelope({**res, "action": "would_" + ("update" if action == "updated" else "add")})
    res["backup"] = _backup(path)
    cfg["mcpServers"] = {**servers, "clause": entry}
    _write(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return envelope({**res, "action": action})
