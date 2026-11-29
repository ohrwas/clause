"""Fast change detection: parallel full re-syncs and fast polling of specific markets.

Threading model: fetching happens on worker threads; every SQLite write and every `on_event` call happens on
the thread that called sync_cycle / watch_refs. The Store is therefore only ever used from one thread, so there
is no lock to get wrong. (Other clause processes are still serialised by BEGIN IMMEDIATE + the 30s busy timeout.)

`stop` is anything with is_set() and wait(timeout) -> bool, normally a threading.Event.
"""

from __future__ import annotations

import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from .diff import version_diff
from .http import Http
from .models import VENUES, parse_ref
from .store import Store, now_iso
from .venues import fetch_market, iter_markets

try:
    from . import SCHEMA_VERSION
except ImportError:  # interface adds it to __init__
    SCHEMA_VERSION = 1
BATCH = 2000
MAX_CLOSED_EVENTS = 100  # market_closed events for markets nobody pairs or watches are capped per venue per cycle
_DONE = object()

Event = dict
OnEvent = Callable[[Event], None]


def _event(kind: str, **fields) -> Event:
    return {"schema_version": SCHEMA_VERSION, "event": kind, "at": now_iso(), **fields}


def _emit(on_event: OnEvent, ev: Event) -> None:
    try:
        on_event(ev)
    except (BrokenPipeError, KeyboardInterrupt):
        raise
    except Exception:  # a broken consumer must not kill detection
        pass


def refs_to_watch(store: Store) -> list[str]:
    """Markets worth polling every minute: both sides of every confirmed pair, plus the watchlist."""
    return sorted(set(store.confirmed_refs()) | set(store.watch_list()))


def _announce_changes(store: Store, changes: list[dict], on_event: OnEvent) -> None:
    """rules_changed for each change, then pair_demoted for each confirmed pair it breaks."""
    for c in changes:
        row = store.get(c["ref"]) or {}
        _emit(on_event, _event(
            "rules_changed", ref=c["ref"], title=c.get("title"), url=row.get("url"),
            old_hash=c["old_hash"], new_hash=c["new_hash"],
            diff=version_diff(store.rule_text(c["old_hash"]), store.rule_text(c["new_hash"])),
            flags=row.get("flags") or [],
        ))
        for p in store.pairs_affected_by(c["ref"]):
            _emit(on_event, _event(
                "pair_demoted", match_id=p["match_id"], ref=c["ref"], side=p["side"], reason="rules_changed",
                old_hash=p["confirmed_hash"], new_hash=p["current_hash"],
            ))


def _fetch_venue(venue: str, http_factory, q: queue.Queue, stop, skipped: list[str]) -> None:
    """Worker: stream a venue's open markets into q as batches; always ends with (_DONE, venue, error|None)."""
    err = None
    http = None
    try:
        http = http_factory()
        batch: list = []
        for m in iter_markets(http, venue, on_skip=skipped.append):
            batch.append(m)
            if len(batch) >= BATCH:
                if not _put(q, (venue, batch), stop):
                    return
                batch = []
            if stop.is_set():
                return
        if batch:
            _put(q, (venue, batch), stop)
    except Exception as e:  # reported as an error event; the other venues carry on
        err = e
    finally:
        try:
            http and http.client.close()
        except Exception:
            pass
        _put(q, (_DONE, venue, err), stop)


def _put(q: queue.Queue, item, stop) -> bool:
    while True:
        try:
            q.put(item, timeout=0.5)
            return True
        except queue.Full:
            if stop is not None and stop.is_set():
                return False


class _Either:
    """is_set() is true when the caller's stop or this cycle's own event is set."""

    def __init__(self, a, b):
        self.a, self.b = a, b

    def is_set(self) -> bool:
        return self.a.is_set() or self.b.is_set()


PRUNE_DAYS = 30  # markets closed longer ago than this are deleted (daily, during sync)

def sync_cycle(
    store: Store, http_factory: Callable[[], Http] = Http, venues=None, on_event: OnEvent | None = None, stop=None
) -> dict:
    """One full re-sync of `venues` (default: every venue), fetched in parallel, written by this thread.

    Emits rules_changed / pair_demoted / market_closed / error events as they are found, and cycle_done last.
    Returns {"started", "seconds", "stopped", "venues": {venue: {seen, new, changed, stale, skipped, seconds,
    partial?, error?}}, "errors": ["venue: message", ...]}. Never raises for a venue failure.
    """
    on_event = on_event or (lambda ev: None)
    outer = stop or threading.Event()
    cycle_stop = threading.Event()  # private to this cycle; workers watch it, not the caller's stop
    stop = _Either(outer, cycle_stop)
    venues = list(venues or VENUES)
    started = now_iso()
    t0 = time.monotonic()
    q: queue.Queue = queue.Queue(maxsize=8)
    skipped: dict[str, list[str]] = {v: [] for v in venues}
    res = {v: {"seen": 0, "new": 0, "changed": 0, "skipped": 0, "seconds": 0.0} for v in venues}
    threads = [
        threading.Thread(target=_fetch_venue, args=(v, http_factory, q, stop, skipped[v]), daemon=True, name=f"clause-{v}")
        for v in venues
    ]
    for t in threads:
        t.start()

    pending, stop_seen_at = set(venues), None
    try:
        while pending:
            try:
                item = q.get(timeout=0.5)
            except queue.Empty:
                if stop.is_set():
                    stop_seen_at = stop_seen_at or time.monotonic()
                    if time.monotonic() - stop_seen_at > 5:  # abandon workers stuck in a slow request (daemon threads)
                        break
                continue
            if item[0] is _DONE:
                _, v, e = item
                pending.discard(v)
                res[v]["seconds"] = round(time.monotonic() - t0, 1)
                if e is not None:
                    res[v]["error"] = _describe(e)
                continue
            v, batch = item
            try:
                s = store.upsert_markets(batch)
            except Exception as e:  # e.g. database locked by another process: report, keep draining
                res[v]["error"] = res[v].get("error") or _describe(e)
                continue
            for k in ("seen", "new", "changed"):
                res[v][k] += s[k]
            _announce_changes(store, s["changes"], on_event)
    finally:  # however the drain ends (even an exception from on_event/the store), release the workers
        cycle_stop.set()
        for t in threads:
            t.join(timeout=2)

    stopped = outer.is_set()
    for v in venues:
        r = res[v]
        r["skipped"] = len(skipped[v])
        if "error" in r or stopped or v in pending:
            r["partial"] = True
            if "error" in r:
                _emit(on_event, _event("error", venue=v, error=r["error"]))
            continue
        # Complete sync: markets that left the open feed are stale. Outage protection: an empty or tiny feed
        # (fewer than half the stored markets) closes nothing and is reported as an error instead.
        before = store.live_count(v) - r["new"]
        if r["seen"] >= max(1, before // 2):
            r["stale"] = _close_stale(store, v, started, on_event)
            store.set_full_sync(v, started)  # lets status tell "first sync still loading" from "fresh"
        else:
            r["partial"] = True
            _emit(on_event, _event("error", venue=v, error=f"{v} returned far fewer markets than stored; not marking stale"))
    if not stopped and store.prune_due():  # at most once a day: drop markets closed 30+ days ago
        try:
            pruned = store.prune(PRUNE_DAYS)
            if pruned["markets"]:
                _emit(on_event, _event("pruned", **pruned))
        except sqlite3.Error as e:
            _emit(on_event, _event("error", error=f"prune failed: {e}"))
    result = {
        "started": started, "seconds": round(time.monotonic() - t0, 1), "stopped": stopped, "venues": res,
        "errors": [f"{v}: {r['error']}" for v, r in res.items() if "error" in r],
    }
    _emit(on_event, _event("cycle_done", seconds=result["seconds"], stopped=stopped, venues=res))
    return result


def _close_stale(store: Store, venue: str, started: str, on_event: OnEvent) -> int:
    closing = store.closing_refs(venue, started)
    n = store.mark_stale(venue, started)
    watched, extra = set(refs_to_watch(store)), 0
    for c in closing:
        pairs = store.pairs_affected_by(c["ref"])
        if not (pairs or c["ref"] in watched):
            extra += 1
            if extra > MAX_CLOSED_EVENTS:
                continue
        _emit(on_event, _event("market_closed", ref=c["ref"], title=c["title"], url=c["url"]))
        for p in pairs:
            _emit(on_event, _event(
                "pair_demoted", match_id=p["match_id"], ref=c["ref"], side=p["side"], reason="closed",
                old_hash=p["confirmed_hash"], new_hash=p["current_hash"],
            ))
    return n


def run_loop(
    store: Store, venues=None, interval: float = 60, on_event: OnEvent | None = None, stop=None,
    http_factory: Callable[[], Http] = Http,
) -> None:
    """Repeat sync_cycle every `interval` seconds (start to start; back to back if a cycle is slower) until
    stop is set. A failing cycle emits an error event and the loop carries on."""
    on_event = on_event or (lambda ev: None)
    stop = stop or threading.Event()
    while not stop.is_set():
        t0 = time.monotonic()
        try:
            sync_cycle(store, http_factory, venues, on_event, stop)
        except (BrokenPipeError, KeyboardInterrupt):
            raise
        except Exception as e:
            _emit(on_event, _event("error", error=_describe(e)))
        if stop.wait(max(0.0, interval - (time.monotonic() - t0))):
            break


def watch_refs(
    store: Store, refs: list[str] | Callable[[], list[str]], interval: float = 60, on_event: OnEvent | None = None,
    stop=None, concurrency: int = 8, http_factory: Callable[[], Http] = Http,
) -> None:
    """Poll specific markets every `interval` seconds, `concurrency` at a time, until stop is set.

    `refs` is a list, or a callable returning one (re-read each round, e.g. `lambda: refs_to_watch(store)`, so
    newly confirmed pairs are picked up). Emits rules_changed, pair_demoted, a per-ref error on failure, and a
    heartbeat {refs, errors, seconds} after every round.
    """
    on_event = on_event or (lambda ev: None)
    stop = stop or threading.Event()
    http = http_factory()
    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            while not stop.is_set():
                t0 = time.monotonic()
                current = list(refs() if callable(refs) else refs)
                errors = _poll_round(store, http, pool, current, on_event)
                _emit(on_event, _event("heartbeat", refs=len(current), errors=errors, seconds=round(time.monotonic() - t0, 2)))
                if stop.wait(max(0.0, interval - (time.monotonic() - t0))):
                    break
    finally:
        try:
            http.client.close()
        except Exception:
            pass


def _poll_round(store: Store, http, pool: ThreadPoolExecutor, refs: list[str], on_event: OnEvent) -> int:
    def fetch(ref):
        venue, ident = parse_ref(ref)
        return fetch_market(http, venue, ident)

    futs = {pool.submit(fetch, r): r for r in refs}
    errors = 0
    for f in as_completed(futs):  # results are written here, on the caller's thread, as soon as each arrives
        ref = futs[f]
        try:
            stats = store.upsert_markets([f.result()])
        except (BrokenPipeError, KeyboardInterrupt):
            raise
        except Exception as e:
            errors += 1
            _emit(on_event, _event("error", ref=ref, error=_describe(e)))
            continue
        _announce_changes(store, stats["changes"], on_event)
    return errors


def _describe(e: BaseException) -> str:
    msg = str(e).strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__
