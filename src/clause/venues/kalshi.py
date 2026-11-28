"""Kalshi public market data (no auth needed for reads)."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator

import httpx

from ..http import Http
from ..models import Market, VenueError

BASE = "https://api.elections.kalshi.com/trade-api/v2"
_PLACEHOLDER_URLS = {"https://kalshi.com/", "https://kalshi.com", ""}


def _clean(text: str | None) -> str:
    """Drop Kalshi's legal boilerplate paragraph; keep everything that affects resolution."""
    paras = re.split(r"\n\s*\n", text or "")
    keep = [p.strip() for p in paras if p.strip() and not p.strip().startswith("Kalshi is not affiliated")]
    return "\n\n".join(keep)


def _float(x) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _price(m: dict) -> float | None:
    last = _float(m.get("last_price_dollars"))
    if last:
        return last
    bid, ask = _float(m.get("yes_bid_dollars")), _float(m.get("yes_ask_dollars"))
    if bid and ask and ask - bid <= 0.2:  # ignore empty 1c/99c placeholder books
        return round((bid + ask) / 2, 4)
    return None


def _sources(event: dict) -> list[str]:
    out = []
    for s in event.get("settlement_sources") or []:
        name = (s.get("name") or "").strip()
        url = (s.get("url") or "").strip()
        if not name and url in _PLACEHOLDER_URLS:
            continue
        out.append(f"{name} ({url})" if url not in _PLACEHOLDER_URLS else name)
    return out


def normalize(m: dict, event: dict) -> Market:
    rules = "\n\n".join(p for p in (_clean(m.get("rules_primary")), _clean(m.get("rules_secondary"))) if p)
    if m.get("early_close_condition"):
        rules += "\n\n" + m["early_close_condition"].strip()
    series = event.get("series_ticker") or ""
    event_title = " ".join(x for x in (event.get("title"), event.get("sub_title")) if x) or None
    return Market(
        venue="kalshi",
        id=m["ticker"],
        event_id=m.get("event_ticker") or event.get("event_ticker"),
        event_title=event_title,
        title=m.get("title") or "",
        outcome=m.get("yes_sub_title") or None,
        rules=rules.strip(),
        sources=_sources(event),
        close_time=m.get("close_time"),
        status=m.get("status"),
        category=event.get("category"),
        url=f"https://kalshi.com/markets/{series.lower()}" if series else None,
        yes_price=_price(m),
        volume=_float(m.get("volume_fp")),
    )


def iter_markets(
    http: Http, max_events: int | None = None, status: str = "open", on_skip: Callable[[str], None] | None = None
) -> Iterator[Market]:
    """Yield every market, page by page. Malformed individual markets are skipped (reported via on_skip)."""
    cursor, seen, used = None, 0, set()
    while True:
        params = {"status": status, "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = http.get_json(f"{BASE}/events", params=params)
        if not isinstance(data, dict):
            raise VenueError("Kalshi returned an unexpected response (expected a JSON object)")
        events = data.get("events") or []
        if not isinstance(events, list):
            raise VenueError("Kalshi returned an unexpected 'events' field")
        for ev in events:
            if not isinstance(ev, dict):
                continue
            for m in ev.get("markets") or []:
                try:
                    yield normalize(m, ev)
                except (KeyError, TypeError, AttributeError) as e:
                    if on_skip:
                        on_skip(f"kalshi market skipped ({type(e).__name__}: {e})")
            seen += 1
            if max_events and seen >= max_events:
                return
        cursor = data.get("cursor")
        if not cursor or not events or cursor in used:  # guard against a non-advancing cursor
            return
        used.add(cursor)


def _listed_event(http: Http, event_ticker: str, series_ticker: str, max_pages: int = 5) -> dict | None:
    """The event exactly as the bulk /events feed (what `sync` stores) returns it, or None if it isn't open.

    /events/{ticker} renders settlement_sources slightly differently from the feed (placeholder text such as
    '<area>'), which would register as a rule change on every live fetch after a sync.
    """
    cursor = None
    for _ in range(max_pages):
        params = {"series_ticker": series_ticker, "status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = http.get_json(f"{BASE}/events", params=params)
        if not isinstance(data, dict):
            return None
        for ev in data.get("events") or []:
            if isinstance(ev, dict) and ev.get("event_ticker") == event_ticker:
                return ev
        cursor = data.get("cursor")
        if not cursor:
            return None
    return None


def fetch_market(http: Http, ticker: str) -> Market:
    try:
        m = http.get_json(f"{BASE}/markets/{ticker}")["market"]
        ev = http.get_json(f"{BASE}/events/{m['event_ticker']}").get("event") or {}
        if ev.get("series_ticker"):
            try:
                listed = _listed_event(http, m["event_ticker"], ev["series_ticker"])
            except (httpx.HTTPError, ValueError):  # best effort: the single-event view is still usable
                listed = None
            if listed:
                ev = listed
                m = next((x for x in listed.get("markets") or [] if x.get("ticker") == m.get("ticker")), m)
        return normalize(m, ev)
    except (KeyError, TypeError, AttributeError) as e:
        raise VenueError(f"Kalshi returned an unexpected response for {ticker} ({type(e).__name__}: {e})") from e
