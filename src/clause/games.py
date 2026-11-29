"""Same game, same side? Structured matching of head-to-head game markets across venues.

Text similarity is the wrong tool for games: Kalshi says "Toronto wins", Polymarket US says "TOR Maple Leafs vs PIT
Penguins". Both venues do state the league, the local game date and the two teams, so a game is identified by
(league, date, {team, team}) and a side by which of the two teams the contract pays on. Pure functions, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

# Polymarket US league code (from the market slug) -> Kalshi game-winner series. Soccer is left out on purpose:
# its moneylines are three-way (draw) on Polymarket US and are not head-to-head team sides.
LEAGUE_SERIES = {
    "nba": "KXNBAGAME", "wnba": "KXWNBAGAME", "nfl": "KXNFLGAME", "nhl": "KXNHLGAME", "mlb": "KXMLBGAME",
    "cbb": "KXNCAAMBGAME", "wcbb": "KXNCAAWBGAME", "cfb": "KXNCAAFGAME", "ahl": "KXAHLGAME",
    "cs2": "KXCS2GAME", "val": "KXVALORANTGAME", "lol": "KXLOLGAME", "dota2": "KXDOTA2GAME",
}
_SERIES_LEAGUE = {v: k for k, v in LEAGUE_SERIES.items()}
_MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}

_K_EVENT = re.compile(r"^(KX[A-Z0-9]+?GAME)-(\d\d)([A-Z]{3})(\d\d)(?:\d{4})?[A-Z0-9]+$")
_K_TEAMS = re.compile(r"^\s*(.+?)\s+vs\.?\s+(.+?)\s+([A-Z0-9]{2,6})\s+vs\.?\s+([A-Z0-9]{2,6})\b")
_P_EVENT = re.compile(r"^aec-([a-z0-9]+)-([a-z0-9]+)-([a-z0-9]+)-(\d{4}-\d\d-\d\d)$")

# Words that turn one school into another: "Oregon" is not "Oregon State", "Texas" is not "Texas Tech".
_MODIFIERS = {
    "state", "st", "tech", "am", "and", "christian", "southern", "northern", "eastern", "western", "central",
    "international", "baptist", "methodist", "poly", "polytechnic", "university", "college", "city", "valley",
}


def _tokens(name: str) -> tuple[str, ...]:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\([^)]*\)", " ", s).replace("&", " and ").replace("a and m", "am")
    toks = [t for t in re.split(r"[^a-z0-9]+", s) if t]
    return tuple("state" if t == "st" else t for t in toks)


def names_match(kalshi_name: str, polyus_name: str) -> bool:
    """Kalshi's city/school ("Oregon St.", "Los Angeles C") is the start of Polymarket US's full team name
    ("Oregon State Beavers", "Los Angeles Chargers"), and what follows is a nickname, not "State"/"Tech"/..."""
    k, p = _tokens(kalshi_name), _tokens(polyus_name)
    if not k or len(k) > len(p):
        return False
    for kt, pt in zip(k, p):
        if not (kt == pt or (len(kt) == 1 and pt.startswith(kt))):
            return False
    return len(p) == len(k) or p[len(k)] not in _MODIFIERS


_K_NAMES_TWICE = re.compile(r"^\s*(.+?)\s+vs\.?\s+(.+?)\s+\1\s+vs\.?\s+\2\b")  # esports: "A vs. B A vs. B (Nov 30)"


def _code(name: str) -> str:
    return "".join(_tokens(name))


@lru_cache(maxsize=400_000)
def _kalshi(ref: str, event_id: str, event_title: str, outcome: str) -> tuple | None:
    ev = _K_EVENT.match(event_id or "")
    if not ev or ev.group(1) not in _SERIES_LEAGUE or ev.group(3) not in _MONTHS or not ref.startswith("kalshi:"):
        return None
    tm = _K_TEAMS.match(event_title or "")
    if tm:
        teams = ((tm.group(3).lower(), tm.group(1).strip()), (tm.group(4).lower(), tm.group(2).strip()))
    else:
        nm = _K_NAMES_TWICE.match(event_title or "")
        if not nm:
            return None
        teams = ((_code(nm.group(1)), nm.group(1).strip()), (_code(nm.group(2)), nm.group(2).strip()))
    side = ref.rsplit("-", 1)[-1].lower()
    if side not in (teams[0][0], teams[1][0]):  # ticker suffix isn't a listed code: identify the side by its name
        named = [c for c, n in teams if outcome and _tokens(n) == _tokens(outcome)]
        side = named[0] if len(named) == 1 else side
    date = f"20{ev.group(2)}-{_MONTHS[ev.group(3)]:02d}-{ev.group(4)}"
    return _SERIES_LEAGUE[ev.group(1)], date, teams, side


@lru_cache(maxsize=400_000)
def _polyus(ref: str, event_id: str, event_title: str, outcome: str) -> tuple | None:
    ev = _P_EVENT.match(event_id or "")
    if not ev or not ref.startswith("polyus:") or "." not in ref:
        return None
    league, c1, c2, date = ev.groups()
    side = ref.rsplit(".", 1)[-1]
    if side not in (c1, c2):
        return None
    names = [n.strip() for n in (event_title or "").split(" vs ")] if event_title else []
    own = (outcome or "").strip()
    if len(names) == 2 and own in names:
        other = names[1] if names[0] == own else names[0]
        name_of = {side: own, (c2 if side == c1 else c1): other}
    else:
        name_of = {}
    teams = ((c1, name_of.get(c1)), (c2, name_of.get(c2)))
    return league, date, teams, side


def kalshi_game(m: dict) -> tuple | None:
    """(league, date, ((code, name), (code, name)), side_code) for a Kalshi game-winner market, else None."""
    return _kalshi(str(m.get("ref") or ""), str(m.get("event_id") or ""), str(m.get("event_title") or ""),
                   str(m.get("outcome") or ""))


def polyus_game(m: dict) -> tuple | None:
    """(league, date, ((code, name|None), ...), side_code) for one side of a Polymarket US moneyline, else None."""
    return _polyus(str(m.get("ref") or ""), str(m.get("event_id") or ""), str(m.get("event_title") or ""),
                   str(m.get("outcome") or ""))


def _team_same(kt: tuple, pt: tuple) -> bool:
    (kcode, kname), (pcode, pname) = kt, pt
    return kcode == pcode or bool(pname and (names_match(kname, pname) or _tokens(kname) == _tokens(pname)))


def same_game(a: dict, b: dict) -> dict | None:
    """{"same_side": bool} when a and b (either order) are the same game on Kalshi and Polymarket US, else None.

    Same league, same local date, and the two teams pair up one-to-one in exactly one way (by code or name).
    """
    k, p = (a, b) if str(a.get("ref") or "").startswith("kalshi:") else (b, a)
    kg, pg = kalshi_game(k), polyus_game(p)
    if not kg or not pg or kg[0] != pg[0] or kg[1] != pg[1]:
        return None
    (k0, k1), (p0, p1) = kg[2], pg[2]
    straight = _team_same(k0, p0) and _team_same(k1, p1)
    crossed = _team_same(k0, p1) and _team_same(k1, p0)
    if straight == crossed:  # no consistent pairing, or an ambiguous one
        return None
    pairing = {k0[0]: p0[0], k1[0]: p1[0]} if straight else {k0[0]: p1[0], k1[0]: p0[0]}
    if kg[3] not in pairing:  # e.g. a Kalshi "TIE" market: not a team side
        return None
    return {"same_side": pairing[kg[3]] == pg[3]}


def game_key(m: dict) -> tuple | None:
    """(league, date) bucket for a game market on either venue, used to find candidates quickly."""
    g = kalshi_game(m) or polyus_game(m)
    return (g[0], g[1]) if g else None
