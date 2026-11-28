from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field

VENUES = ("kalshi", "poly", "polyus")


class ClauseError(ValueError):
    """A problem the user can act on (bad input, bad DB path, venue trouble). Shown as one line, never a traceback."""


class VenueError(ClauseError):
    """A venue replied with something unusable (bad JSON, missing fields)."""

_VENUE_ALIASES = {
    "kalshi": "kalshi", "k": "kalshi", "poly": "poly", "pm": "poly", "polymarket": "poly",
    "polyus": "polyus", "pmus": "polyus", "polymarket-us": "polyus",
}


@dataclass
class Market:
    """One binary contract, normalized across venues."""

    venue: str  # "kalshi" | "poly"
    id: str  # Kalshi ticker | Polymarket market slug
    event_id: str | None
    event_title: str | None
    title: str
    outcome: str | None  # Kalshi yes_sub_title | Polymarket groupItemTitle
    rules: str
    sources: list[str] = field(default_factory=list)
    close_time: str | None = None
    status: str | None = None
    category: str | None = None
    url: str | None = None
    yes_price: float | None = None
    volume: float | None = None

    @property
    def ref(self) -> str:
        return f"{self.venue}:{self.id}"

    @property
    def full_rules(self) -> str:
        """Rules text plus resolution sources: the unit that is versioned and hashed."""
        text = self.rules.strip()
        if self.sources:
            text += "\n\nResolution sources: " + "; ".join(self.sources)
        return text

    @property
    def rules_hash(self) -> str:
        return rules_hash(self.full_rules)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ref"] = self.ref
        return d


def rules_hash(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def parse_venue(venue: str) -> str:
    """Normalize a --venue value (kalshi, poly, pm, ...). Raises ClauseError."""
    v = _VENUE_ALIASES.get((venue or "").strip().lower())
    if not v:
        raise ClauseError(f"unknown venue '{venue}' (use kalshi, poly or polyus)")
    return v


def parse_ref(ref: str) -> tuple[str, str]:
    """Parse 'kalshi:TICKER' / 'poly:slug' (also accepts Polymarket URLs and bare ids). Raises ClauseError."""
    ref = (ref or "").strip()
    if not ref:
        raise ClauseError("empty market ref (use kalshi:TICKER or poly:slug)")
    m = re.match(r"https?://(?:www\.)?polymarket\.com/(?:event|market)/(?:[^/]+/)?([^/?#]+)", ref)
    if m:
        return "poly", m.group(1)
    m = re.match(r"https?://(?:www\.)?polymarket\.us/event/([^/?#]+)", ref)
    if m:
        return "polyus", m.group(1)
    if re.match(r"https?://", ref):
        raise ClauseError(f"can't read a market from '{ref}' (use kalshi:TICKER, poly:slug, polyus:slug or a polymarket.com/polymarket.us event URL)")
    if ":" in ref:
        venue, _, ident = ref.partition(":")
        v = _VENUE_ALIASES.get(venue.strip().lower())
        if not v:
            raise ClauseError(f"unknown venue '{venue}' in ref '{ref}' (use kalshi:, poly: or polyus:)")
        ident = ident.strip()
        if v == "kalshi":
            ident = ident.upper()  # Kalshi tickers are always upper-case
    else:
        # Bare id: Kalshi tickers are upper-case, Polymarket slugs are lower-case.
        v = "kalshi" if ref.upper() == ref and any(c.isalpha() for c in ref) else "poly"
        ident = ref
    if not _IDENT.fullmatch(ident):
        raise ClauseError(
            f"malformed market id '{ident}' in ref '{ref}'" if ident else f"missing market id in ref '{ref}'"
        )
    return v, ident
