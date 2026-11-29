"""Polymarket US public market data (gateway.polymarket.us, no auth needed for reads).

A Polymarket US market can have two *sides* (e.g. a moneyline: one per team). Each side is its own tradeable
contract, so it becomes one Market with id ``<slug>.<side-key>``. A plain Yes/No market stays one Market (id = slug).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator

import httpx

from ..http import Http
from ..models import Market, VenueError

BASE = "https://gateway.polymarket.us/v1"
PAGE = 500  # the gateway's maximum page size


def _float(x) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-._")


def _side_keys(sides: list[dict]) -> list[str]:
    """Stable keys, one per side, never positional: team abbreviation, else the side's own API id, else its name."""
    def unique(keys):
        return all(keys) and len(set(keys)) == len(keys)

    for pick in (
        lambda s: _slug(str((s.get("team") or {}).get("abbreviation") or s.get("description") or "")),
        lambda s: f"s{_slug(str(s['id']))}" if s.get("id") not in (None, "") else "",
        lambda s: _slug(str(s.get("description") or "")),
    ):
        keys = [pick(s) for s in sides]
        if unique(keys):
            return keys
    raise KeyError("marketSides (no stable side key)")


def _txt(x) -> str | None:
    return None if x is None else str(x)


def _is_yes_no(sides: list[dict]) -> bool:
    return {str(s.get("description", "")).strip().lower() for s in sides} == {"yes", "no"}


def _status(m: dict) -> str:
    if m.get("closed"):
        return "closed"
    return "active" if m.get("active") else "inactive"


def normalize(m: dict) -> list[Market]:
    """One Market per side (or a single Market for a Yes/No market). Raises KeyError/TypeError on bad payloads."""
    slug = m["slug"]
    if not slug or not isinstance(slug, str):
        raise KeyError("slug")
    sides = [s for s in (m.get("marketSides") or []) if isinstance(s, dict)]
    common = dict(
        venue="polyus",
        event_id=slug,
        event_title=None,
        title=_txt(m.get("question")) or "",
        rules=(_txt(m.get("description")) or "").strip(),
        close_time=_txt(m.get("endDate")),
        status=_status(m),
        category=_txt(m.get("category")),
        url=f"https://polymarket.us/event/{slug}",
        volume=None,
    )
    if len(sides) < 2 or _is_yes_no(sides):
        yes = next((s for s in sides if str(s.get("description", "")).strip().lower() == "yes"), None)
        return [Market(id=slug, outcome=_txt(m.get("title")) or None, yes_price=_float((yes or {}).get("price")), **common)]
    names = [_team_name(s) for s in sides]
    if _is_moneyline(m) and all(names):
        # Full team names ("Toronto Maple Leafs") let a game be matched to Kalshi, which names teams by city/school
        # ("Toronto"). Not part of the rules hash, so this never registers as a rule change.
        common["event_title"] = " vs ".join(names)
    return [
        Market(
            id=f"{slug}.{key}",
            outcome=(name if common["event_title"] else None) or str(s.get("description") or "") or None,
            yes_price=_float(s.get("price")),
            **common,
        )
        for key, s, name in zip(_side_keys(sides), sides, names)
    ]


def _team_name(side: dict) -> str | None:
    team = side.get("team")
    name = team.get("name") if isinstance(team, dict) else None
    return str(name).strip() or None if name else None


def _is_moneyline(m: dict) -> bool:
    return "moneyline" in {str(m.get("marketType") or "").lower(), str(m.get("sportsMarketType") or "").lower()}


def iter_markets(
    http: Http, max_events: int | None = None, on_skip: Callable[[str], None] | None = None
) -> Iterator[Market]:
    """Yield every open market (one per side), paging by offset. Malformed markets are skipped (via on_skip)."""
    offset, seen = 0, 0
    first_id = None
    while True:
        params = {"active": "true", "closed": "false", "limit": PAGE, "offset": offset}
        data = http.get_json(f"{BASE}/markets", params=params)
        if not isinstance(data, dict):
            raise VenueError("Polymarket US returned an unexpected response (expected a JSON object)")
        markets = data.get("markets") or []
        if not isinstance(markets, list):
            raise VenueError("Polymarket US returned an unexpected 'markets' field")
        if not markets:
            return
        head = repr(markets[0])
        if offset and head == first_id:  # server ignored the offset: stop instead of looping forever
            return
        if offset == 0:
            first_id = head
        for m in markets:
            try:
                if not isinstance(m, dict):
                    raise TypeError("market is not an object")
                if m.get("closed"):
                    continue
                yield from normalize(m)
            except (KeyError, TypeError, AttributeError) as e:
                if on_skip:
                    on_skip(f"polyus market skipped ({type(e).__name__}: {e})")
            seen += 1
            if max_events and seen >= max_events:
                return
        if len(markets) < PAGE:
            return
        offset += len(markets)


def _get(http: Http, path: str) -> dict | None:
    try:
        data = http.get_json(f"{BASE}/{path}")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return None
        raise
    m = data.get("market") if isinstance(data, dict) else None
    return m if isinstance(m, dict) else None


def fetch_market(http: Http, ident: str) -> Market:
    """ident: market slug, numeric id, or '<slug>.<side-key>'."""
    try:
        m = _get(http, f"market/id/{ident}" if ident.isdigit() else f"market/slug/{ident}")
        want = None
        if m is None and "." in ident and not ident.isdigit():
            slug, _, want = ident.rpartition(".")
            m = _get(http, f"market/slug/{slug}")
        if m is None:
            raise VenueError(f"Polymarket US has no market '{ident}'")
        out = normalize(m)
        if want is None:
            if len(out) == 1:
                return out[0]
            keys = ", ".join(x.id for x in out)
            raise VenueError(f"'{ident}' has {len(out)} sides; pick one with polyus:<slug>.<side>. Sides: {keys}")
        for x in out:
            if x.id == ident:
                return x
        raise VenueError(f"Polymarket US market '{m['slug']}' has no side '{want}' (sides: {', '.join(x.id for x in out)})")
    except (KeyError, TypeError, AttributeError) as e:
        raise VenueError(f"Polymarket US returned an unexpected response for {ident} ({type(e).__name__}: {e})") from e
