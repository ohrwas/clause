from __future__ import annotations

from collections.abc import Callable, Iterator

from ..http import Http
from ..models import Market
from . import kalshi, polymarket, polymarket_us


def fetch_market(http: Http, venue: str, ident: str) -> Market:
    if venue == "kalshi":
        return kalshi.fetch_market(http, ident)
    if venue == "polyus":
        return polymarket_us.fetch_market(http, ident)
    return polymarket.fetch_market(http, ident)


def iter_markets(
    http: Http, venue: str, max_events: int | None = None, on_skip: Callable[[str], None] | None = None
) -> Iterator[Market]:
    if venue == "kalshi":
        return kalshi.iter_markets(http, max_events=max_events, on_skip=on_skip)
    if venue == "polyus":
        return polymarket_us.iter_markets(http, max_events=max_events, on_skip=on_skip)
    return polymarket.iter_markets(http, max_events=max_events, on_skip=on_skip)
