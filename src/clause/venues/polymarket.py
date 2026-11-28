"""Polymarket public market data via the Gamma API (no auth needed for reads)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator

import httpx

from ..http import Http
from ..models import Market, VenueError

GAMMA = "https://gamma-api.polymarket.com"


def _float(x) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _yes_price(m: dict) -> float | None:
    prices = m.get("outcomePrices")
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except json.JSONDecodeError:
            prices = None
    return _float(prices[0]) if isinstance(prices, list) and prices else None


def _category(event: dict) -> str | None:
    for t in event.get("tags") or []:
        if isinstance(t, dict) and t.get("label") and t["label"].lower() != "all":
            return t["label"]
    return None


def _status(m: dict) -> str:
    if m.get("closed"):
        return "closed"
    return "active" if m.get("active") else "inactive"


def normalize(m: dict, event: dict) -> Market:
    rules = (m.get("description") or event.get("description") or "").strip()
    src = (m.get("resolutionSource") or event.get("resolutionSource") or "").strip()
    ev_slug = event.get("slug")
    return Market(
        venue="poly",
        id=m["slug"],
        event_id=ev_slug,
        event_title=event.get("title"),
        title=m.get("question") or "",
        outcome=m.get("groupItemTitle") or None,
        rules=rules,
        sources=[src] if src else [],
        close_time=m.get("endDate") or event.get("endDate"),
        status=_status(m),
        category=_category(event),
        url=f"https://polymarket.com/event/{ev_slug}" if ev_slug else None,
        yes_price=_yes_price(m),
        volume=_float(m.get("volumeNum") or m.get("volume")),
    )


def iter_markets(
    http: Http, max_events: int | None = None, on_skip: Callable[[str], None] | None = None
) -> Iterator[Market]:
    """Yield every active market, page by page. Malformed individual markets are skipped (reported via on_skip)."""
    cursor, seen, used = None, 0, set()
    while True:
        params = {"active": "true", "closed": "false", "limit": 100}
        if cursor:
            params["after_cursor"] = cursor
        data = http.get_json(f"{GAMMA}/events/keyset", params=params)
        if not isinstance(data, dict):
            raise VenueError("Polymarket returned an unexpected response (expected a JSON object)")
        events = data.get("events") or []
        if not isinstance(events, list):
            raise VenueError("Polymarket returned an unexpected 'events' field")
        for ev in events:
            if not isinstance(ev, dict):
                continue
            for m in ev.get("markets") or []:
                try:
                    if m.get("closed") or not m.get("slug"):
                        continue
                    yield normalize(m, ev)
                except (KeyError, TypeError, AttributeError) as e:
                    if on_skip:
                        on_skip(f"poly market skipped ({type(e).__name__}: {e})")
            seen += 1
            if max_events and seen >= max_events:
                return
        cursor = data.get("next_cursor")
        if not cursor or not events or cursor in used:  # guard against a non-advancing cursor
            return
        used.add(cursor)


def _from_event(http: Http, slug: str) -> Market:
    """A Polymarket URL for a multi-market event carries the *event* slug; resolve it to its one market."""
    ev = http.get_json(f"{GAMMA}/events/slug/{slug}")
    if isinstance(ev, list):
        ev = ev[0] if ev else None
    if not isinstance(ev, dict):
        raise VenueError(f"Polymarket has no market or event '{slug}'")
    markets = [m for m in ev.get("markets") or [] if isinstance(m, dict) and m.get("slug") and not m.get("closed")]
    if len(markets) == 1:
        return normalize(markets[0], ev)
    if not markets:
        raise VenueError(f"Polymarket event '{slug}' has no open markets")
    names = ", ".join(m["slug"] for m in markets[:8]) + (" …" if len(markets) > 8 else "")
    raise VenueError(f"'{slug}' is an event with {len(markets)} markets; pick one with poly:<market-slug>. Markets: {names}")


def fetch_market(http: Http, slug: str) -> Market:
    try:
        try:
            if slug.isdigit():
                m = http.get_json(f"{GAMMA}/markets/{slug}")
            else:
                m = http.get_json(f"{GAMMA}/markets/slug/{slug}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404 and not slug.isdigit():
                return _from_event(http, slug)
            raise
        if isinstance(m, list):  # some Gamma endpoints wrap a single market in a list
            m = m[0] if m else None
        if not isinstance(m, dict) or not m.get("slug"):
            raise VenueError(f"Polymarket returned no market for '{slug}'")
        events = m.get("events") or [{}]
        return normalize(m, events[0] if isinstance(events[0], dict) else {})
    except (KeyError, TypeError, AttributeError) as e:
        raise VenueError(f"Polymarket returned an unexpected response for {slug} ({type(e).__name__}: {e})") from e
