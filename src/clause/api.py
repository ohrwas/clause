"""Python API. The CLI (`--json`) and the MCP server are thin wrappers around this module, so all three agree.

    from clause import Clause
    c = Clause()                       # default DB (~/.clause/clause.db) or $CLAUSE_DB
    c.check("kalshi:T", "polyus:slug") # {"verdict": "SAFE" | "NOT_SAFE", "reasons": [...], ...}

Every method returns a plain dict identical to the matching CLI `--json` output
(`schema_version` included; lists are wrapped as {"items": [...]}) and raises `ClauseError` for user errors.
"""

from __future__ import annotations

import json
import queue
import re
import shutil
import sqlite3
import subprocess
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
_CLOSED = {"stale", "closed", "settled", "finalized", "resolved", "determined", "inactive"}
SAFE_FLOOR = 0.75  # an ad-hoc `check` of two markets that are not in the registry needs at least this match score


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
    try:
        m = fetch_market(http or Http(), venue, ident)
    except ClauseError:
        raise
    except Exception as e:  # anything the venue can throw at us: report it, don't crash
        raise ClauseError(f"{ref}: {describe(e)}") from e
    stats = store.upsert_markets([m])
    d = m.to_dict()
    d["full_rules"] = m.full_rules
    return d, stats


def has_data(store: Store) -> bool:
    return store.db.execute("SELECT 1 FROM markets LIMIT 1").fetchone() is not None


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


def _classify(row: dict, k: dict, o: dict) -> dict:
    """Tier for a stored match. Uses matcher's classify(); until it lands, nothing is ever 'tradeable'."""
    f = getattr(match_mod, "classify", None)
    if f:
        return f(row, k, o, row["differences"])
    tier = {"rejected": "rejected", "confirmed": "review"}.get(row["status"], "candidate")
    return {"tier": tier, "reasons": ["tradeable gate unavailable in this build"] if tier == "review" else []}


def _is_strict(row: dict, k: dict, o: dict) -> bool:
    f = getattr(match_mod, "auto_tier", None)  # TODO(precision): confirm auto_tier's signature and return value
    if not f:
        return False
    try:
        t = f(row, k, o, row["differences"])
    except TypeError:
        return False
    return t == "strict" or (isinstance(t, dict) and t.get("tier") == "strict")


def _pair_item(store: Store, row: dict, now: datetime) -> dict:
    k, o = store.get(row["kalshi_ref"]) or {}, store.get(row["poly_ref"]) or {}
    c = _classify(row, k, o)
    tier = "review" if c["tier"] == "candidate" else c["tier"]
    if c["tier"] == "candidate" and _is_strict(row, k, o):
        tier = "strict"
    kp, op = k.get("yes_price"), o.get("yes_price")
    return {
        "match_id": row["match_id"], "tier": tier, "reasons": list(c.get("reasons") or []), "status": row["status"],
        "score": row["score"], "kalshi": _side(k, row["kalshi_ref"], now), "other": _side(o, row["poly_ref"], now),
        "gap": round(abs(kp - op), 4) if isinstance(kp, (int, float)) and isinstance(op, (int, float)) else None,
        "differences": row["differences"],
    }


def match_view(store: Store, r: dict) -> dict:
    k, p = store.get(r["kalshi_ref"]) or {}, store.get(r["poly_ref"]) or {}

    def side(ref, m):
        return {"ref": ref, "venue": ref.partition(":")[0], "title": title_of(m) if m else None, "close_time": m.get("close_time"),
                "yes_price": m.get("yes_price"), "url": m.get("url")}

    return {
        "match_id": r["match_id"], "status": r["status"], "score": r["score"],
        "rules_differ": bool(r["differences"]), "differences": r["differences"],
        "kalshi": side(r["kalshi_ref"], k), "poly": side(r["poly_ref"], p),  # "poly" holds the other venue (poly: or polyus:)
    }


def sync_venue(store: Store, http: Http, v: str, max_events=None, on_progress=None, on_warn=None) -> dict:
    """Sync one venue. A failure midway keeps what was fetched and returns stats with partial=True and error."""
    t0, started, counter, skipped = time.time(), now_iso(), {"n": 0}, []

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
    if not stats.get("partial") and max_events is None:
        # Complete sync: markets that dropped out of the open feed are marked stale (hidden from search/flags/match).
        before = store.live_count(v) - stats["new"]
        if stats["seen"] >= max(1, before // 2):
            stats["stale"] = store.mark_stale(v, started)
        else:
            warn(f"{v} returned far fewer markets than stored; not marking missing ones stale")
    for note in skipped[:3]:
        warn(note)
    if len(skipped) > 3:
        warn(f"… and {len(skipped) - 3} more malformed markets skipped")
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


# ------------------------------------------------------------------ the API


class Clause:
    def __init__(self, db: str | Path | None = None):
        self.db = db
        self._store: Store | None = None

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

    def check(self, a: str, b: str, live: bool = False) -> dict:
        """SAFE only if a and b are the same contract with no material (high/medium) rule difference."""
        ma, _ = load(a, live, self.store)
        mb, _ = load(b, live, self.store)
        diffs = compare_rules(ma, mb)
        reasons: list[str] = []
        pair = {ma["venue"]: ma, mb["venue"]: mb}
        k, o = pair.get("kalshi"), (mb if ma["venue"] == "kalshi" else ma)
        row, tier = None, None
        if k is None or o is k or ma["venue"] == mb["venue"]:
            reasons.append("pairs are Kalshi vs another venue; these two are not")
        else:
            row = self.store.get_match(match_mod.match_id(k["ref"], o["ref"]))
            if row:
                tier = _classify(row, k, o)
                if row["status"] == "rejected":
                    reasons.append("this pair was rejected as not the same event")
                elif tier["tier"] in ("review", "rejected") and row["status"] == "confirmed":
                    reasons += tier["reasons"] or ["confirmed pair needs review"]
                tier = tier["tier"]
                score = row["score"]
            else:
                found = match_mod.find_candidates([k], [o], min_score=SAFE_FLOOR, top_k=1)
                score = found[0]["score"] if found else None
            if score is None or score < SAFE_FLOOR:
                reasons.append(f"these do not look like the same event (match score below {SAFE_FLOOR})")
        for x in (ma, mb):
            if (x.get("status") or "").lower() in _CLOSED:
                reasons.append(f"{x['ref']} is not open (status {x.get('status')})")
        reasons += [f"{d['code']}: {d['message']}" for d in diffs if d["severity"] in ("high", "medium")]
        now = datetime.now(timezone.utc)
        return envelope({
            "verdict": "NOT_SAFE" if reasons else "SAFE", "safe": not reasons, "reasons": reasons,
            "match_id": row["match_id"] if row else None, "tier": tier,
            "a": _side(ma, ma["ref"], now), "b": _side(mb, mb["ref"], now), "differences": diffs,
        })

    def pairs(self, tier: str = "tradeable", against: str | None = None, limit: int = 100) -> dict:
        """Kalshi <-> other-venue pairs for the given tier, best score first, with both prices and their age."""
        if tier not in TIERS:
            raise ClauseError(f"--tier must be one of: {', '.join(TIERS)}")
        if limit < 1:
            raise ClauseError("--limit must be 1 or more")
        venue = parse_venue(against) if against else None
        if venue == "kalshi":
            raise ClauseError("--against must be a non-Kalshi venue (poly or polyus)")
        now, items = datetime.now(timezone.utc), []
        rows = self.store.list_matches("confirmed" if tier == "tradeable" else None, False, 0.0, 10_000_000)
        for r in rows:
            if venue and not r["poly_ref"].startswith(venue + ":"):
                continue
            it = _pair_item(self.store, r, now)
            if tier == "all" or it["tier"] == tier:
                items.append(it)
                if len(items) >= limit:
                    break
        return envelope(items)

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
        http, result = Http(), {}
        for v in vs:
            result[v] = sync_venue(self.store, http, v, max_events)
            if result[v].get("error") == "interrupted":
                break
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

_SERVER = {"command": "clause", "args": ["mcp"]}
_TOML = '[mcp_servers.clause]\ncommand = "clause"\nargs = ["mcp"]\n'


def _backup(path: Path) -> str | None:
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(path, dest)
    return str(dest)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def connect(agent: str, print_only: bool = False, home: Path | None = None) -> dict:
    """Register `clause mcp` with an agent. Idempotent; edits keep existing entries and back the file up first."""
    agent = (agent or "").strip().lower()
    if agent not in AGENTS:
        raise ClauseError(f"unknown agent '{agent}' (use {', '.join(AGENTS)}; any other MCP agent: run `clause mcp` as a stdio server)")
    home = home or Path.home()
    res: dict = {"agent": agent, "printed_only": print_only}
    if agent == "claude":
        cmd = ["claude", "mcp", "add", "--scope", "user", "clause", "--", "clause", "mcp"]
        res["command"] = " ".join(cmd)
        if print_only:
            return envelope({**res, "action": "would_run"})
        if not shutil.which("claude"):
            raise ClauseError(f"the `claude` CLI is not on PATH; run this yourself: {res['command']}")
        p = subprocess.run(cmd, capture_output=True, text=True)
        said = (p.stdout + p.stderr).strip()
        if p.returncode and "already exists" not in said:
            raise ClauseError(f"`{res['command']}` failed: {said or p.returncode}")
        return envelope({**res, "action": "unchanged" if p.returncode else "added"})
    if agent == "codex":
        path = home / ".codex" / "config.toml"
        res.update(path=str(path), config=_TOML)
        text = path.read_text() if path.exists() else ""
        if re.search(r'^\s*\[mcp_servers\.("clause"|clause)\]', text, re.M):
            return envelope({**res, "action": "unchanged"})
        if print_only:
            return envelope({**res, "action": "would_add"})
        res["backup"] = _backup(path)
        _write(path, text + ("\n" if text and not text.endswith("\n\n") else "") + _TOML)
        return envelope({**res, "action": "added"})
    path = home / ".cursor" / "mcp.json"
    res.update(path=str(path), config=json.dumps({"mcpServers": {"clause": _SERVER}}, indent=2))
    try:
        cfg = json.loads(path.read_text()) if path.exists() and path.read_text().strip() else {}
        servers = cfg.setdefault("mcpServers", {})
        if not isinstance(cfg, dict) or not isinstance(servers, dict):
            raise ValueError("unexpected structure")
    except ValueError as e:
        raise ClauseError(f"{path} is not valid JSON for Cursor ({e}); fix or move it, then re-run") from None
    if servers.get("clause") == _SERVER:
        return envelope({**res, "action": "unchanged"})
    action = "updated" if "clause" in servers else "added"
    if print_only:
        return envelope({**res, "action": "would_" + ("update" if action == "updated" else "add")})
    res["backup"] = _backup(path)
    servers["clause"] = _SERVER
    _write(path, json.dumps(cfg, indent=2) + "\n")
    return envelope({**res, "action": action})
