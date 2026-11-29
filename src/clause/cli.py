"""clause CLI. Every command takes --json for agent-friendly output."""

from __future__ import annotations

import functools
import json
import math
import os
import sys
import threading
import time
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__
from .api import (
    AGENTS, EMPTY_HINT, TIERS, Clause, compare_payload, connect, describe, envelope, event, has_data,
    confirm_match, load, match_view, rules_payload, run_sync, split_rules,
)
from .api import title_of as _title
from .diff import compare, version_diff
from .http import Http
from .match import find_candidates, match_id
from .models import VENUES, ClauseError, parse_ref, parse_venue
from .rules import analyze
from .store import Store, now_iso
from .venues import fetch_market, iter_markets

app = typer.Typer(
    help="Resolution-rules parser, differ, watcher and cross-venue match registry for Kalshi and Polymarket.\n\n"
    "\b\nQuickstart:\n"
    "  clause check <a> <b>   same bet? SAFE (exit 0) or NOT SAFE (exit 1) + reasons. No setup needed\n"
    "  clause sync            snapshot every market (once, ~5 min) for pairs / search / flags\n"
    "  clause pairs           pairs that are safe to trade across venues\n\n"
    "AI agents: `clause connect claude|codex|cursor` (data then stays fresh automatically).\n"
    "Market refs: kalshi:TICKER, poly:slug, polyus:slug[.side] (Polymarket URLs work too).",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
match_app = typer.Typer(help="Cross-venue match registry (Kalshi <-> Polymarket / Polymarket US).", no_args_is_help=True)
watch_app = typer.Typer(help="Watch markets for rule changes.", no_args_is_help=True)
app.add_typer(match_app, name="match")
app.add_typer(watch_app, name="watch")

out = Console(soft_wrap=True, emoji=False)
err = Console(stderr=True, soft_wrap=True, emoji=False)
SEV_STYLE = {"high": "bold red", "medium": "yellow", "low": "cyan", "info": "dim"}

JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON (for scripts and agents).")]
LiveOpt = Annotated[bool, typer.Option("--live", help="Fetch fresh from the venue instead of the local snapshot.")]

_state: dict = {"db": None}


def _version_cb(value: bool) -> None:
    if value:
        out.print(__version__)
        raise typer.Exit()


@app.callback()
def _main(
    db: Annotated[Optional[str], typer.Option("--db", envvar="CLAUSE_DB", help="SQLite path (default ~/.clause/clause.db).")] = None,
    version: Annotated[bool, typer.Option("--version", callback=_version_cb, is_eager=True, help="Show version and exit.")] = False,
):
    _state["db"] = db


def _store(current_analysis: bool = False) -> Store:
    return _clause(current_analysis).store


def _clause(current_analysis: bool = False) -> Clause:
    c = Clause(_state["db"])
    if current_analysis and c.store.analysis_stale():
        err.print("Rules analyzer was updated; re-scoring stored markets…")
        err.print(f"  re-scored {c.store.reanalyze():,} markets")
    return c


def _scrub(obj):
    """Replace NaN/Infinity (not valid JSON) with null."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub(v) for v in obj]
    return obj


def _dumps(data, **kw) -> str:
    try:
        return json.dumps(data, default=str, allow_nan=False, **kw)
    except ValueError:
        return json.dumps(_scrub(data), default=str, allow_nan=False, **kw)


def _emit(data, as_json: bool) -> bool:
    """Print JSON and return True when --json is set; caller handles human output otherwise."""
    if as_json:
        sys.stdout.write(_dumps(envelope(data), indent=2) + "\n")
    return as_json


def _fail(msg: str, as_json: bool, code: int = 1):
    if as_json:
        sys.stdout.write(_dumps(envelope({"error": msg})) + "\n")
    err.print(f"[red]error:[/red] {escape(msg)}")
    raise typer.Exit(code)


def _describe(e: BaseException) -> str:
    return describe(e, _state.get("db"))


def _guard(fn):
    """Turn every failure into one clean message and a proper exit code. No tracebacks."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        json_out = bool(kwargs.get("json_out"))
        try:
            return fn(*args, **kwargs)
        except (typer.Exit, typer.Abort, typer.BadParameter):
            raise
        except KeyboardInterrupt:
            err.print("[yellow]interrupted[/yellow]")
            raise typer.Exit(130)
        except BrokenPipeError:
            _silence_stdout()
            raise typer.Exit(0)
        except Exception as e:
            if os.environ.get("CLAUSE_DEBUG"):
                raise
            _fail(_describe(e), json_out)

    return wrapper


def _silence_stdout() -> None:
    """The reader (e.g. `head`) went away: point stdout at /dev/null so interpreter shutdown stays quiet."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError):
        pass


def _need(ok: bool, msg: str, json_out: bool) -> None:
    if not ok:
        _fail(msg, json_out)


def _venue_opt(venue: str | None) -> str | None:
    return parse_venue(venue) if venue is not None else None


_split_rules = split_rules


def _load(ref: str, live: bool, store: Store, http: Http | None = None):
    return load(ref, live, store, http)


def _load_or_fail(ref: str, live: bool, store: Store, as_json: bool):
    return load(ref, live, store)  # failures are ClauseErrors; _guard prints them


def _fmt_price(p) -> str:
    return f"{p * 100:.0f}¢" if isinstance(p, (int, float)) else "–"


def _fmt_vol(v) -> str:
    if not isinstance(v, (int, float)):
        return "–"
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if v >= div:
            return f"{v / div:.1f}{unit}"
    return f"{v:.0f}"


# ------------------------------------------------------------------ sync / search / status


@app.command()
@_guard
def sync(
    venue: Annotated[str, typer.Option(help="kalshi, poly, polyus or all.")] = "all",
    max_events: Annotated[Optional[int], typer.Option(help="Stop after N events per venue (for quick tests).")] = None,
    loop: Annotated[bool, typer.Option("--loop", help="Keep re-syncing forever; print one JSON event per line (rules_changed, pair_demoted, ...).")] = False,
    interval: Annotated[int, typer.Option(help="With --loop: seconds between cycles.")] = 60,
    json_out: JsonOpt = False,
):
    """Snapshot every open market's rules into the local store and record any rule changes.

    If a venue fails midway, everything already fetched is kept, the result is marked partial
    and the exit code is 1. Ctrl-C keeps what was fetched too (exit 130).
    """
    venues = list(VENUES) if venue.strip().lower() == "all" else [parse_venue(venue)]
    _need(max_events is None or max_events >= 1, "--max-events must be 1 or more", json_out)
    if loop:
        _need(interval >= 1, "--interval must be 1 or more seconds", json_out)
        from .background import exit_with_parent, sync_lock

        def loop_once_locked(store, on_event, stop):
            with sync_lock(store.path) as got:
                if not got:  # another loop (e.g. started by an agent's `clause mcp`) already keeps this DB fresh
                    err.print(f"Another `clause sync --loop` is already keeping {escape(str(store.path))} fresh. Nothing to do.")
                    return
                exit_with_parent(stop)
                _live().run_loop(store, venues, interval, on_event, stop)

        return _run_events(loop_once_locked)
    store = _store(current_analysis=True)
    if not json_out:
        err.print("[bold]Syncing " + ", ".join(venues) + "[/bold]")
    result = run_sync(
        store, venues, max_events,
        on_warn=lambda msg: err.print(f"[yellow]warning:[/yellow] {escape(msg)}"),
        on_progress=None if json_out else lambda vv, n: err.print(f"  {vv}: {n:,} markets…"),
    )
    failed = any(s.get("partial") for s in result.values())
    interrupted = any(s.get("error") == "interrupted" for s in result.values())
    for v, stats in result.items():
        if stats.get("partial"):
            err.print(
                f"[red]{v} sync stopped early:[/red] {escape(str(stats.get('error', 'incomplete')))}. "
                f"Kept {stats['seen']:,} markets already fetched; re-run [bold]clause sync[/bold] to finish."
            )
    errors = [f"{v}: {s['error']}" for v, s in result.items() if s.get("error")]
    payload = {**result, "error": "; ".join(errors)} if errors else result
    if not _emit(payload, json_out):
        for v, s in result.items():
            tag = " [red](partial)[/red]" if s.get("partial") else ""
            out.print(
                f"[bold]{v}[/bold]{tag}: {s['seen']:,} markets · {s['new']:,} new · "
                f"[{'red' if s['changed'] else 'green'}]{s['changed']:,} rule changes[/] · {s['seconds']}s"
                + (f" · {s['stale']:,} no longer open" if s.get("stale") else "")
            )
            for c in s["changes"][:10]:
                out.print(f"  [red]changed[/red] {escape(c['ref'])}  {escape(c['title'] or '')}")
            if s["changed"] > 10:
                out.print(f"  … run [bold]clause changes[/bold] to see all {s['changed']}")
    if interrupted:
        raise typer.Exit(130)
    if failed:
        raise typer.Exit(1)


def _live():
    from .api import _live as live

    return live()


def _run_events(run) -> None:
    """Run a live loop (sync --loop / watch --pairs), printing each event as a JSON line until Ctrl-C."""
    store, stop = _store(current_analysis=True), threading.Event()
    try:
        run(store, lambda e: _jsonl(e), stop)
    except KeyboardInterrupt:
        stop.set()
        err.print("[yellow]stopped[/yellow]")


@app.command()
@_guard
def search(
    query: str,
    venue: Annotated[Optional[str], typer.Option(help="kalshi, poly or polyus.")] = None,
    limit: int = 20,
    json_out: JsonOpt = False,
):
    """Find markets in the local snapshot by title text (run `clause sync` first)."""
    _need(limit >= 1, "--limit must be 1 or more", json_out)
    c = _clause()
    data = c.search(query, venue, limit)
    if _emit(data, json_out):
        return
    rows = data["items"]
    if not rows:
        out.print("No matches. " + (EMPTY_HINT if not has_data(c.store) else "Try other words."))
        return
    t = Table(show_lines=False)
    for col in ("ref", "market", "price", "vol", "risk"):
        t.add_column(col, no_wrap=col != "ref" and col != "market", overflow="fold" if col == "ref" else "ellipsis")
    for r in rows:
        t.add_row(escape(r["ref"]), escape(_title(r))[:90], _fmt_price(r["yes_price"]), _fmt_vol(r["volume"]), str(r["risk_score"]))
    out.print(t)


@app.command()
@_guard
def status(json_out: JsonOpt = False):
    """Show the local store location and what it holds."""
    from . import background
    from .api import data_status, trust_strict_default

    s = _store()
    fresh = data_status(s, running=background.running(s.path))
    data = {"db": str(s.path), **s.counts(), "watchlist": s.watch_list(), "background_sync": fresh["background_sync"],
            "fresh": fresh["fresh"], "freshness": fresh["venues"], "trust_strict": trust_strict_default()}
    if _emit(data, json_out):
        return
    out.print(f"db: {escape(data['db'])}")
    out.print("markets: " + " · ".join(f"{v} {data.get(v, 0):,}" for v in VENUES))
    if not has_data(s):
        out.print(EMPTY_HINT)
    else:
        ages = " · ".join(f"{v} {_age(x['age_seconds'])} ago" for v, x in fresh["venues"].items())
        out.print(f"last synced: {ages}  ({'[green]fresh[/green]' if fresh['fresh'] else '[yellow]stale: run clause sync, or keep clause sync --loop running[/yellow]'})")
    out.print(f"background sync: {'running' if data['background_sync'] else 'off'}"
              + (" · [yellow]CLAUSE_TRUST_STRICT on[/yellow]" if data["trust_strict"] else ""))
    out.print(f"rule changes recorded: {data['changes']:,} · matches: {data['matches']:,} · watching: {len(data['watchlist'])}")


@app.command()
@_guard
def prune(
    days: Annotated[int, typer.Option(help="Delete markets that closed more than this many days ago.")] = 30,
    json_out: JsonOpt = False,
):
    """Shrink the local database: delete markets closed more than N days ago (with their history and pairs).

    Runs automatically once a day during sync; open markets and anything recent are never touched.
    """
    _need(days >= 1, "--days must be 1 or more", json_out)
    data = _store().prune(days)
    if not _emit(data, json_out):
        out.print(f"Deleted {data['markets']:,} closed market(s) older than {days} days "
                  f"({data['matches']:,} pairs, {data['changes']:,} change records, {data['rule_texts']:,} rules texts).")


# ------------------------------------------------------------------ rules / flags


@app.command()
@_guard
def rules(
    ref: Annotated[str, typer.Argument(help="kalshi:TICKER, poly:slug, polyus:slug or a Polymarket URL.")],
    live: LiveOpt = False,
    text: Annotated[bool, typer.Option("--text/--no-text", help="Include the full rules text.")] = True,
    json_out: JsonOpt = False,
):
    """Parse one market's resolution rules: key facts plus ambiguity flags."""
    m, _ = _load_or_fail(ref, live, _store(), json_out)
    a = analyze(m["rules"], m.get("sources"))
    data = rules_payload(m, text, a)
    if _emit(data, json_out):
        return
    out.print(f"[bold]{escape(data['title'])}[/bold]")
    out.print(f"{escape(data['ref'])} · closes {escape(str(data['close_time']))} · price {_fmt_price(data['yes_price'])} · {escape(data.get('url') or '')}")
    risk_style = "red" if a.score >= 30 else "yellow" if a.score >= 15 else "green"
    out.print(f"\nRisk score: [{risk_style}]{a.score}/100[/]")
    if not a.flags:
        out.print("  [green]No ambiguity flags.[/green]")
    for f in a.flags:
        out.print(f"  [{SEV_STYLE[f.severity]}]{f.severity.upper():6}[/] {escape(f.code)}: {escape(f.message)}")
        if f.evidence:
            out.print(f"         [dim]“{escape(f.evidence)}”[/dim]")
    out.print("\n[bold]Facts[/bold]")
    out.print(f"  sources:   {escape('; '.join(m.get('sources') or []) or '–')}")
    out.print(f"  named:     {escape('; '.join(a.named_sources) or '–')}")
    out.print(f"  dates:     {escape(', '.join(a.dates) or '–')}")
    out.print(f"  times:     {escape(', '.join(a.times) or '–')}   tz: {escape(', '.join(a.timezones) or '–')}")
    out.print(f"  numbers:   {', '.join(f'{n:g}' for n in a.numbers[:12]) or '–'}")
    if text:
        out.print("\n[bold]Rules[/bold]")
        out.print(escape(m["rules"]))


@app.command()
@_guard
def flags(
    venue: Annotated[Optional[str], typer.Option(help="kalshi, poly or polyus.")] = None,
    min_score: Annotated[int, typer.Option(help="Minimum risk score (0-100).")] = 30,
    flag: Annotated[Optional[str], typer.Option(help="Only markets with this flag code, e.g. ANNOUNCE_VS_OCCUR.")] = None,
    query: Annotated[Optional[str], typer.Option(help="Title contains this text.")] = None,
    limit: int = 25,
    json_out: JsonOpt = False,
):
    """Scan the local snapshot for the riskiest rules, biggest markets first."""
    _need(limit >= 1, "--limit must be 1 or more", json_out)
    store = _store(current_analysis=True)
    rows = store.flagged(_venue_opt(venue), min_score, flag, query, limit)
    if _emit(
        [{k: r[k] for k in ("ref", "title", "event_title", "outcome", "risk_score", "flags", "volume", "yes_price", "close_time", "url")} for r in rows],
        json_out,
    ):
        return
    if not rows:
        out.print(EMPTY_HINT if not has_data(store) else "Nothing matched; try a lower --min-score.")
        return
    t = Table()
    for c in ("ref", "risk", "flags", "vol", "market"):
        t.add_column(c)
    for r in rows:
        t.add_row(escape(r["ref"]), str(r["risk_score"]), ", ".join(r["flags"] or []), _fmt_vol(r["volume"]), escape(_title(r))[:70])
    out.print(t)


# ------------------------------------------------------------------ diff / changes


@app.command()
@_guard
def diff(
    ref_a: Annotated[str, typer.Argument(help="Market to diff over time, or side A of a comparison.")],
    ref_b: Annotated[Optional[str], typer.Argument(help="Optional side B: compare two markets' rules.")] = None,
    live: LiveOpt = False,
    all_versions: Annotated[bool, typer.Option("--all", help="Show every recorded version, not just the last change.")] = False,
    text: Annotated[bool, typer.Option("--text", help="For two markets, also print a sentence-level text diff.")] = False,
    json_out: JsonOpt = False,
):
    """Diff a market's rules over time, or compare two markets (e.g. Kalshi vs Polymarket)."""
    store = _store()
    a, _ = _load_or_fail(ref_a, live, store, json_out)

    if ref_b is None:
        versions = store.versions(a["ref"])
        pairs = list(zip(versions, versions[1:]))
        if not all_versions:
            pairs = pairs[-1:]
        data = {
            "ref": a["ref"], "title": _title(a), "versions": [{"hash": v["hash"], "first_seen": v["first_seen"]} for v in versions],
            "diffs": [
                {"from": x["hash"], "to": y["hash"], "at": y["first_seen"], "diff": version_diff(x["text"], y["text"], x["first_seen"], y["first_seen"])}
                for x, y in pairs
            ],
        }
        if _emit(data, json_out):
            return
        out.print(f"[bold]{escape(data['title'])}[/bold] ({escape(a['ref'])})")
        if len(versions) < 2:
            first = versions[0]["first_seen"] if versions else "never"
            out.print(f"Only one rules version recorded (first seen {first}). History builds as you re-run sync/watch.")
            return
        for d in data["diffs"]:
            out.print(f"\n[bold]Changed at {escape(str(d['at']))}[/bold]")
            _print_diff(d["diff"])
        return

    b, _ = _load_or_fail(ref_b, live, store, json_out)
    data = compare_payload(a, b, text)
    diffs = data["differences"]
    if _emit(data, json_out):
        return
    out.print(f"A  {escape(a['ref'])}  {escape(data['a']['title'])}")
    out.print(f"B  {escape(b['ref'])}  {escape(data['b']['title'])}\n")
    _print_differences(diffs)
    if text:
        out.print()
        _print_diff(data["text_diff"])


def _print_differences(diffs: list[dict]) -> None:
    if not diffs:
        out.print("[green]No material rule differences detected.[/green]")
        return
    for d in diffs:
        out.print(f"[{SEV_STYLE[d['severity']]}]{d['severity'].upper():6}[/] {escape(d['code'])}: {escape(d['message'])}")
        if d.get("a") is not None or d.get("b") is not None:
            out.print(f"         [dim]A: {escape(str(d.get('a')))}  |  B: {escape(str(d.get('b')))}[/dim]")


def _print_diff(lines: list[str]) -> None:
    for line in lines:
        if line.startswith(("+++", "---")):
            out.print(f"[bold]{escape(line)}[/bold]")
        elif line.startswith("+"):
            out.print(f"[green]{escape(line)}[/green]")
        elif line.startswith("-"):
            out.print(f"[red]{escape(line)}[/red]")
        elif line.startswith("@@"):
            out.print(f"[dim]{escape(line)}[/dim]")
        else:
            out.print(escape(line))


@app.command()
@_guard
def changes(
    since: Annotated[Optional[str], typer.Option(help="ISO time or relative: 24h, 7d, 2w.")] = None,
    limit: int = 50,
    json_out: JsonOpt = False,
):
    """List rule changes detected by sync/watch, newest first."""
    _need(limit >= 1, "--limit must be 1 or more", json_out)
    c = _clause()
    data = c.changes(since, limit)
    if _emit(data, json_out):
        return
    rows = data["items"]
    if not rows:
        out.print(EMPTY_HINT if not has_data(c.store) else "No rule changes recorded yet. Changes appear after a second sync or a watch run.")
        return
    t = Table()
    for c in ("detected", "ref", "market"):
        t.add_column(c)
    for r in rows:
        t.add_row(escape(r["detected_at"] or ""), escape(r["ref"] or ""), escape(r.get("title") or "")[:80])
    out.print(t)
    out.print("See a change: [bold]clause diff <ref>[/bold]")


# ------------------------------------------------------------------ watch


@watch_app.command("add")
@_guard
def watch_add(refs: list[str], json_out: JsonOpt = False):
    """Add markets to the watchlist (and snapshot their current rules)."""
    parsed = [parse_ref(r) for r in refs]  # reject malformed refs before touching the network
    store, http = _store(), Http()
    added, errors = [], []
    for ref, (venue, ident) in zip(refs, parsed):
        try:
            m = fetch_market(http, venue, ident)
        except Exception as e:
            errors.append({"ref": ref, "error": _describe(e)})
            err.print(f"[red]error:[/red] {escape(ref)}: {escape(_describe(e))}")
            continue
        store.upsert_markets([m])
        store.watch_add(m.ref)
        added.append(m.ref)
    payload = {"added": added}
    if errors:
        payload.update(error="; ".join(f"{e['ref']}: {e['error']}" for e in errors), errors=errors)
    if not _emit(payload, json_out) and added:
        out.print("Watching: " + escape(", ".join(added)))
    if errors:
        raise typer.Exit(1)


@watch_app.command("remove")
@_guard
def watch_remove(refs: list[str], json_out: JsonOpt = False):
    """Remove markets from the watchlist."""
    store = _store()
    removed = [f"{v}:{i}" for v, i in map(parse_ref, refs) if store.watch_remove(f"{v}:{i}")]
    if not _emit({"removed": removed}, json_out):
        out.print("Removed: " + (escape(", ".join(removed)) or "nothing"))


@watch_app.command("list")
@_guard
def watch_list(json_out: JsonOpt = False):
    """Show the watchlist."""
    refs = _store().watch_list()
    if not _emit(refs, json_out):
        out.print(escape("\n".join(refs)) or "Watchlist is empty. Add with: clause watch add <ref>")


@watch_app.command("run")
@_guard
def watch_run(
    interval: Annotated[Optional[int], typer.Option(help="Seconds between polls (default 60).")] = None,
    once: Annotated[bool, typer.Option("--once", help="Poll once and exit (for cron).")] = False,
    pairs: Annotated[bool, typer.Option("--pairs", help="Watch only markets in confirmed pairs (default: those plus the watchlist).")] = False,
):
    """Poll watched markets; print one JSON line per event (rules_changed / pair_demoted / error) to stdout.

    One failing market never stops the others; its error is reported as an event and the loop goes on.
    """
    interval = interval if interval is not None else 60
    _need(interval >= 1, "--interval must be 1 or more seconds", False)
    live, store, stop = _live(), _store(), threading.Event()
    refs = store.confirmed_refs if pairs else (lambda: live.refs_to_watch(store))  # re-read each round
    if not refs():
        err.print("No confirmed pairs yet. Confirm one with: clause match confirm <id> --by NAME" if pairs else "Watchlist is empty. Add with: clause watch add <ref>")
        raise typer.Exit(1)
    err.print(f"Watching {len(refs())} market(s) every {interval}s. Ctrl-C to stop.")

    def emit(e):
        if once and e.get("event") == "heartbeat":  # one full round done (no heartbeat line for cron runs)
            stop.set()
        else:
            _jsonl(e)

    try:
        live.watch_refs(store, refs, interval, emit, stop)
    except KeyboardInterrupt:
        stop.set()
        raise  # _guard turns this into exit 130


def _jsonl(obj: dict) -> None:
    sys.stdout.write(_dumps(event(obj)) + "\n")
    sys.stdout.flush()


# ------------------------------------------------------------------ match registry


_MATCH_STATUSES = ("candidate", "confirmed", "rejected")


_match_view = match_view


@match_app.command("run")
@_guard
def match_run(
    min_score: Annotated[float, typer.Option(help="Minimum similarity (0-1). Below ~0.75 most pairs are different contracts.")] = 0.75,
    top_k: Annotated[int, typer.Option(help="Max Kalshi candidates per Polymarket market.")] = 3,
    query: Annotated[Optional[str], typer.Option(help="Only markets whose title contains this text.")] = None,
    category: Annotated[Optional[str], typer.Option(help="Only markets in this category (substring, either venue).")] = None,
    against: Annotated[str, typer.Option(help="Venue to match Kalshi against: poly (international) or polyus (Polymarket US).")] = "poly",
    json_out: JsonOpt = False,
):
    """Find Kalshi <-> Polymarket (or Polymarket US) pairs in the local snapshot and flag rule differences."""
    _need(top_k >= 1, "--top-k must be 1 or more", json_out)
    other_venue = parse_venue(against)
    _need(other_venue != "kalshi", "--against must be poly or polyus (Kalshi is always one side)", json_out)
    store = _store()

    def keep(m: dict) -> bool:
        if query and query.lower() not in " ".join(str(m.get(k) or "") for k in ("title", "event_title", "outcome")).lower():
            return False
        if category and category.lower() not in (m.get("category") or "").lower():
            return False
        return True

    kalshi = [m for m in store.all_markets("kalshi") if keep(m)]
    poly = [m for m in store.all_markets(other_venue) if keep(m)]
    if not kalshi or not poly:
        _fail(f"need markets from both venues (kalshi {len(kalshi)}, {other_venue} {len(poly)}); run `clause sync` first", json_out)
    if not json_out:
        err.print(f"Matching {len(poly):,} {other_venue} × {len(kalshi):,} Kalshi markets…")
    t0 = time.time()
    cands = find_candidates(
        kalshi, poly, min_score=min_score, top_k=top_k,
        progress=None if json_out else (lambda j, n: err.print(f"  {j:,}/{n:,}") if j else None),
    )
    if not (query or category):
        # full run: drop this venue's unlabeled pairs that no longer qualify (other venues' candidates stay)
        store.db.execute("DELETE FROM matches WHERE status='candidate' AND poly_ref LIKE ?", (other_venue + ":%",))
    for c in cands:
        k = store.get(c["kalshi"]["ref"])
        p = store.get(c["poly"]["ref"])
        k["rules"], p["rules"] = _split_rules(k.get("full_rules")), _split_rules(p.get("full_rules"))
        store.upsert_match(match_id(k["ref"], p["ref"]), k["ref"], p["ref"], c["score"], compare(k, p))
    store.commit()
    ids = [match_id(c["kalshi"]["ref"], c["poly"]["ref"]) for c in cands]
    views = [_match_view(store, store.get_match(i)) for i in ids[:50]]
    summary = {"candidates": len(cands), "rules_differ": sum(1 for v in views if v["rules_differ"]), "seconds": round(time.time() - t0, 1), "top": views}
    if _emit(summary, json_out):
        return
    out.print(f"[bold]{len(cands):,} candidate pairs[/bold] in {summary['seconds']}s")
    _print_match_table(views[:20])
    out.print("Inspect: [bold]clause match show <id>[/bold] · label: [bold]clause match confirm|reject <id>[/bold]")


def _print_match_table(views: list[dict]) -> None:
    t = Table()
    for c in ("id", "score", "status", "differ", "kalshi", "other venue"):
        t.add_column(c, no_wrap=c in ("id", "score", "status"), overflow="fold" if c == "differ" else "ellipsis")
    for v in views:
        codes = sorted({d["code"] for d in v["differences"]})
        t.add_row(
            escape(v["match_id"]), f"{v['score']:.2f}", v["status"],
            "[red]" + ", ".join(codes) + "[/red]" if codes else "[green]no[/green]",
            escape(v["kalshi"]["title"] or v["kalshi"]["ref"])[:45], escape(v["poly"]["title"] or v["poly"]["ref"])[:45],
        )
    out.print(t)


@match_app.command("list")
@_guard
def match_list(
    status: Annotated[Optional[str], typer.Option(help="candidate, confirmed or rejected.")] = None,
    differ_only: Annotated[bool, typer.Option("--differ-only", help="Only pairs whose rules differ.")] = False,
    min_score: float = 0.0,
    limit: int = 50,
    json_out: JsonOpt = False,
):
    """List matches in the registry."""
    _need(status is None or status in _MATCH_STATUSES, f"--status must be one of: {', '.join(_MATCH_STATUSES)}", json_out)
    _need(limit >= 1, "--limit must be 1 or more", json_out)
    store = _store()
    views = [_match_view(store, r) for r in store.list_matches(status, differ_only, min_score, limit)]
    if _emit(views, json_out):
        return
    if not views:
        out.print(EMPTY_HINT if not has_data(store) else "No matches yet. Run [bold]clause match run[/bold].")
        return
    _print_match_table(views)


@match_app.command("show")
@_guard
def match_show(mid: Annotated[str, typer.Argument(metavar="MATCH_ID")], json_out: JsonOpt = False):
    """Show one match with both markets and every rule difference."""
    store = _store()
    r = store.get_match(mid)
    if not r:
        _fail(f"no match {mid}", json_out)
    v = match_view(store, r, fresh=True)  # differences recomputed from today's rules
    if _emit(v, json_out):
        return
    out.print(f"[bold]{escape(v['match_id'])}[/bold] · score {v['score']:.2f} · {v['status']}")
    if v.get("confirmed_at") or v.get("confirmed_by"):
        out.print(f"  confirmed by {escape(str(v.get('confirmed_by') or 'unknown'))} at {escape(str(v.get('confirmed_at') or '?'))}")
    for side in ("kalshi", "poly"):
        s = v[side]
        label = {"kalshi": "Kalshi", "poly": "Polymarket", "polyus": "Polymarket US"}[s["venue"]]
        out.print(f"  {label:13} {escape(s['ref'])}  {_fmt_price(s['yes_price'])}  closes {escape(str(s['close_time']))}")
        out.print(f"         {escape(s['title'] or '')}  [dim]{escape(s['url'] or '')}[/dim]")
    out.print()
    _print_differences(v["differences"])
    out.print(f"\nConfirm (bots: pass --expect so a rules edit in between is caught): [bold]clause match confirm {escape(v['match_id'])} --expect {v['confirm_token']} --by NAME[/bold]")
    out.print(f"Full text diff: [bold]clause diff {escape(v['kalshi']['ref'])} {escape(v['poly']['ref'])} --text[/bold]")


def _set_status(mid: str, status: str, json_out: bool, by: str | None = None, expect: str | None = None) -> None:
    store = _store()
    if status == "confirmed":
        confirm_match(store, mid, by, expect)
    elif not store.set_match_status(mid, status):
        _fail(f"no match {mid}", json_out)
    payload = {"match_id": mid, "status": status, **({"by": by} if by else {})}
    if not _emit(payload, json_out):
        out.print(f"{escape(mid)} → {status}" + (f" (by {escape(by)})" if by else ""))


@match_app.command("confirm")
@_guard
def match_confirm(
    mid: Annotated[str, typer.Argument(metavar="MATCH_ID")],
    by: Annotated[Optional[str], typer.Option("--by", help="Who checked this pair (a name or agent id); recorded with the rules fingerprint.")] = None,
    expect: Annotated[Optional[str], typer.Option("--expect", help="Token from `match show`; fails if either side's rules changed since (recommended for bots).")] = None,
    json_out: JsonOpt = False,
):
    """Label a pair as the same event. Refuses while today's rules show a high or medium difference.

    Records the rules as they are now; if either side's rules change later, the pair drops out of `clause pairs`.
    """
    _set_status(mid, "confirmed", json_out, by, expect)


@match_app.command("reject")
@_guard
def match_reject(mid: Annotated[str, typer.Argument(metavar="MATCH_ID")], json_out: JsonOpt = False):
    """Label a pair as NOT the same event."""
    _set_status(mid, "rejected", json_out)


@match_app.command("export")
@_guard
def match_export(
    status: Annotated[Optional[str], typer.Option(help="Only this status (default: everything not rejected).")] = None,
    out_file: Annotated[Optional[str], typer.Option("--out", help="Write to a file instead of stdout.")] = None,
):
    """Export the registry as JSON: one entry per event with both venue refs and rule differences."""
    _need(status is None or status in _MATCH_STATUSES, f"--status must be one of: {', '.join(_MATCH_STATUSES)}", False)
    store = _store()
    rows = store.list_matches(status, False, 0.0, 10_000_000)
    if not status:
        rows = [r for r in rows if r["status"] != "rejected"]
    data = {"generated_at": now_iso(), "clause_version": __version__, "matches": [_match_view(store, r) for r in rows]}
    payload = _dumps(data, indent=2)
    if out_file:
        try:
            with open(out_file, "w") as f:
                f.write(payload + "\n")
        except OSError as e:
            _fail(f"can't write {out_file}: {e.strerror or e}", False)
        err.print(f"Wrote {len(rows)} matches to {escape(out_file)}")
    else:
        sys.stdout.write(payload + "\n")


@match_app.command("import")
@_guard
def match_import(
    source: Annotated[str, typer.Argument(help="A `clause match export` file, or an https URL to one.")],
    json_out: JsonOpt = False,
):
    """Import confirmed pairs shared by a teammate or the community.

    Each pair is accepted only if both markets' rules today are exactly what the confirmer saw and show no
    material difference; anything else is skipped with the reason. Works without a full sync.
    """
    data = _clause().import_confirmations(source)
    if _emit(data, json_out):
        return
    out.print(f"[bold]{data['imported']}[/bold] pair(s) imported as confirmed.")
    for s in data["skipped"][:20]:
        out.print(f"  [yellow]skipped[/yellow] {escape(s.get('pair') or s.get('entry') or '')}: {escape(s['reason'])}")
    if len(data["skipped"]) > 20:
        out.print(f"  … and {len(data['skipped']) - 20} more (see --json)")
    out.print("See them: [bold]clause pairs[/bold]")


# ------------------------------------------------------------------ pairs / check (for bots and traders)


def _age(sec) -> str:
    if sec is None:
        return "?"
    return f"{sec}s" if sec < 120 else f"{sec // 60}m" if sec < 7200 else f"{sec // 3600}h"


@app.command()
@_guard
def pairs(
    tier: Annotated[str, typer.Option(help="tradeable (default), strict, review or all.")] = "tradeable",
    against: Annotated[Optional[str], typer.Option(help="poly or polyus (default: both).")] = None,
    limit: int = 50,
    json_out: JsonOpt = False,
):
    """Kalshi <-> Polymarket pairs with both refs, prices (and their age), the gap, the tier and the reasons.

    tradeable = confirmed, no material rule difference, both open, rules unchanged since confirmation.
    A rule change on either side drops the pair out of tradeable automatically.
    """
    _need(tier in TIERS, f"--tier must be one of: {', '.join(TIERS)}", json_out)
    c = _clause()
    data = c.pairs(tier, against, limit)
    if _emit(data, json_out):
        return
    items = data["items"]
    if not items:
        if not has_data(c.store):
            out.print(EMPTY_HINT)
        elif tier == "tradeable":
            out.print("No tradeable pairs yet. Strong matches to confirm: [bold]clause pairs --tier strict[/bold] · "
                      "confirm one: [bold]clause match confirm <id> --by NAME[/bold] · or import a team's: [bold]clause match import <file|url>[/bold]")
        else:
            out.print("No pairs in this tier. Build the registry with [bold]clause match run[/bold].")
        return
    t = Table()
    for col in ("tier", "kalshi", "price", "other", "price ", "gap", "why"):
        key = col in ("tier", "price", "price ", "gap")
        t.add_column(col, no_wrap=key, min_width=9 if col == "tier" else None, overflow="fold" if col in ("kalshi", "other") else "ellipsis")
    for it in items:
        k, o = it["kalshi"], it["other"]
        t.add_row(
            it["tier"], escape(k["ref"]), f"{_fmt_price(k['yes_price'])} ({_age(k['price_age_s'])})",
            escape(o["ref"]), f"{_fmt_price(o['yes_price'])} ({_age(o['price_age_s'])})",
            _fmt_price(it["gap"]), escape("; ".join(it["reasons"]))[:60] or "–",
        )
    out.print(t)
    out.print(f"[yellow]Heads-up:[/yellow] {escape(data['price_notice'])}")


@app.command()
@_guard
def check(
    a: Annotated[str, typer.Argument(help="First market (kalshi:TICKER, poly:slug, polyus:slug).")],
    b: Annotated[str, typer.Argument(help="Second market.")],
    live: Annotated[bool, typer.Option("--live/--cached", help="Fetch both markets fresh (default) or use the local snapshot.")] = True,
    json_out: JsonOpt = False,
):
    """Is it safe to treat two markets as the same contract? SAFE or NOT SAFE, with reasons. Needs no sync.

    Exit code: 0 = SAFE, 1 = NOT SAFE, 2 = could not check (bad ref, network, ...). Bots can branch on it.
    """
    try:
        data = _clause().check(a, b, live)
    except (typer.Exit, typer.Abort, KeyboardInterrupt):
        raise
    except Exception as e:
        if os.environ.get("CLAUSE_DEBUG"):
            raise
        _fail(_describe(e), json_out, 2)
    if not _emit(data, json_out):
        out.print(f"A  {escape(data['a']['ref'])}  {escape(data['a']['title'] or '')}")
        out.print(f"B  {escape(data['b']['ref'])}  {escape(data['b']['title'] or '')}\n")
        if data["safe"]:
            out.print("[bold green]SAFE[/bold green]: same contract, no material rule differences.")
        else:
            out.print("[bold red]NOT SAFE[/bold red]")
            for r in data["reasons"]:
                out.print(f"  - {escape(r)}")
        for n in data.get("notes") or []:
            out.print(f"[yellow]note:[/yellow] {escape(n)}")
        low = [d for d in data["differences"] if d["severity"] not in ("high", "medium")]
        if low:
            out.print("[dim]Minor notes:[/dim]")
            _print_differences(low)
    if not data["safe"]:
        raise typer.Exit(1)


# ------------------------------------------------------------------ AI agents


@app.command()
@_guard
def mcp():
    """Run the MCP server on stdio (tools: rules, check, pairs, search, changes, sync). Any MCP-capable agent can use it.

    While it runs it keeps the local data fresh in the background (one `clause sync --loop` per database; set
    CLAUSE_AUTOSYNC=0 to turn that off).
    """
    from .mcp_server import run

    sys.stdout.reconfigure(encoding="utf-8")
    run(_clause())


@app.command("connect")
@_guard
def connect_cmd(
    agent: Annotated[str, typer.Argument(help="claude, codex or cursor.")],
    print_only: Annotated[bool, typer.Option("--print", help="Show what would be done without doing it.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Cursor: replace a different existing `clause` entry.")] = False,
    json_out: JsonOpt = False,
):
    """Register `clause mcp` with an AI agent in one step (idempotent; config files are backed up first).

    Any other MCP-capable agent: point it at the stdio command `clause mcp`.
    """
    data = connect(agent, print_only, force=force)
    if _emit(data, json_out):
        return
    verb = {"added": "Connected", "updated": "Updated", "unchanged": "Already connected", "exists_custom": "Exists (custom), left unchanged"}.get(data["action"], "Would do")
    out.print(f"[bold]{verb}[/bold]: {escape(data.get('command') or data['path'])} ({data['action']})")
    if print_only and data.get("config"):
        out.print(escape(data["config"]))
    if data.get("backup"):
        out.print(f"backup: {escape(data['backup'])}")
    if not print_only and data["action"] != "unchanged":
        out.print("Restart the agent so it picks up the new server.")


if __name__ == "__main__":
    app()
