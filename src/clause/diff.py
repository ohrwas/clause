"""Rule diffs: one market over time, and two markets side by side."""

from __future__ import annotations

import difflib
import re
import unicodedata
from functools import lru_cache
from datetime import UTC, datetime

from .games import same_game
from .rules import SEVERITY_ORDER, analyze, extract_numbers, split_sentences


def split_units(text: str) -> list[str]:
    """Sentence-level units so a one-word edit shows as one changed sentence, not a whole paragraph."""
    return split_sentences(text)


def version_diff(old: str, new: str, old_label: str = "previous", new_label: str = "current") -> list[str]:
    return list(
        difflib.unified_diff(split_units(old), split_units(new), fromfile=old_label, tofile=new_label, lineterm="", n=1)
    )


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # naive stamps are UTC so they compare with aware ones


_SOURCE_STOP = {
    "the", "of", "and", "a", "an", "official", "data", "website", "https", "http", "www", "com", "org", "gov",
    "information", "consensus", "credible", "reporting", "may", "also", "used", "use", "will", "this", "market",
    "that", "for", "from", "per", "any", "other", "sources", "source", "resolution", "news", "reports", "report",
    "determined", "rules", "final", "values", "value", "using", "according", "published", "results", "result",
}


def _source_names(sources: list[str]) -> list[str]:
    """Display names of listed sources: 'France Football (https://...)' -> 'france football'."""
    names = []
    for s in sources:
        name = re.sub(r"\(?https?://\S+\)?", "", s).strip(" ;,.()").lower()
        if len(name) >= 4:
            names.append(name)
    return names


def _source_tokens(sources: list[str], urls: list[str]) -> set[str]:
    toks: set[str] = set()
    for s in list(sources) + list(urls):
        for host in re.findall(r"https?://(?:www\.)?([^/\s)]+)", s):
            toks.add(host.lower())
        for w in re.findall(r"[A-Za-z]{3,}", re.sub(r"https?://\S+", " ", s)):
            if w.lower() not in _SOURCE_STOP:
                toks.add(w.lower())
    return toks


def _sources_overlap(sa: set[str], sb: set[str], names_a: list[str], names_b: list[str], text_a: str, text_b: str) -> bool:
    """Same source if tokens overlap, or if a listed source's name is mentioned in the other side's rules."""
    if sa & sb:
        return True
    la, lb = text_a.lower(), text_b.lower()
    return any(n in lb for n in names_a) or any(n in la for n in names_b)


_TZ_CANON = {
    "eastern": "eastern", "et": "eastern", "est": "eastern", "edt": "eastern",
    "central": "central", "ct": "central", "cst": "central", "cdt": "central",
    "mountain": "mountain", "mt": "mountain", "mst": "mountain", "mdt": "mountain",
    "pacific": "pacific", "pt": "pacific", "pst": "pacific", "pdt": "pacific",
    "utc": "utc", "gmt": "utc",
}


def _canon_tz(tz: str) -> str:
    """ET / EST / EDT / 'Eastern Time' are one zone for deadline purposes; 'UTC-5' stays distinct."""
    if re.search(r"[+-]", tz):
        return re.sub(r"\s", "", tz.upper())
    first = tz.strip().lower().split()[0] if tz.strip() else ""
    return _TZ_CANON.get(first, tz.upper())


def headline(m: dict) -> str:
    return " ".join(x for x in (m.get("title"), m.get("outcome")) if x)


@lru_cache(maxsize=400_000)
def _headline_numbers(title, outcome) -> tuple:
    title = re.sub(r"\s+scheduled for .*$", "", title or "")  # Polymarket US appends the kickoff date and time
    return tuple(extract_numbers(" ".join(x for x in (title, outcome) if x)))


def headline_numbers(m: dict) -> list[float]:
    """Threshold numbers from the market's title/outcome (more reliable than numbers buried in rules)."""
    return list(_headline_numbers(m.get("title"), m.get("outcome")))


def headline_years(m: dict) -> set[str]:
    """Years named in the title/outcome; the event title is only a fallback (it often carries a longer horizon)."""
    def years(text: str) -> set[str]:
        # "before Jan 1, 2027" / "before 2027" is a deadline that covers 2026 only; "by 2027" could mean either reading
        out = set()
        text = re.sub(r"\b(?:before|prior to)\s+(?:jan(?:uary)?\.?\s+(?:1(?:st)?,?\s+)?)?(20[2-4]\d)\b",
                      lambda g: f" {int(g.group(1)) - 1} ", text, flags=re.I)
        for y in re.findall(r"\bby\s+(20[2-4]\d)\b", text, re.I):
            out.add(str(int(y) - 1))
        for y in re.findall(r"\b(20[2-4]\d)-\d\d\b(?!-)", text):  # season "2026-27" spans both years
            out.add(str(int(y) + 1))
        return out | set(re.findall(r"\b(20[2-4]\d)\b", text))
    return years(headline(m)) or years(m.get("event_title") or "")


# ---------------------------------------------------------------- comparators
_INCL_ABOVE = re.compile(r"\bat least\b|\bor (?:more|higher|above|greater)\b|\d\s*%?\+|[≥]|>=", re.I)
_INCL_BELOW = re.compile(r"\bat most\b|\bor (?:less|lower|below|fewer)\b|[≤]|<=", re.I)
_NUM_NEAR = r"(?=\s*(?:[a-z%°]+\s+){0,2}[$\d])"  # "over" only counts as a comparator with a number next to it
_STRICT_ABOVE = re.compile(r"\b(?:above|over|more than|greater than|exceeds?|higher than)\b" + _NUM_NEAR + r"|>", re.I)
_STRICT_BELOW = re.compile(r"\b(?:below|under|less than|fewer than|lower than)\b" + _NUM_NEAR + r"|<", re.I)
_RANGE = re.compile(r"\bbetween\b|(?<![\d.])(?!20\d\d\b)\d+(?:\.\d+)?\s*[°%]?\s*(?:-|–|to)\s*\$?\d", re.I)
_EXACT = re.compile(r"\bexactly\b|\bbe \$?\d", re.I)


def comparator_kinds(m: dict) -> set[str]:
    """Which of above/above_incl/below/below_incl/range/exact the headline states."""
    if (m.get("outcome") or "").strip().lower() == "under" and re.match(r"will the total in ", m.get("title") or "", re.I):
        return {"below"}  # Polymarket US phrases both sides "be more than N"; the outcome says which
    h = headline(m)
    out = set()
    if _INCL_ABOVE.search(h):
        out.add("above_incl")
    if _INCL_BELOW.search(h):
        out.add("below_incl")
    rest = _INCL_BELOW.sub(" ", _INCL_ABOVE.sub(" ", h))
    if _STRICT_ABOVE.search(rest):
        out.add("above")
    if _STRICT_BELOW.search(rest):
        out.add("below")
    if _RANGE.search(h):
        out.add("range")
    if not out and _EXACT.search(h):
        out.add("exact")
    return out


def comparators(m: dict) -> set[str]:
    """Direction only (strict and inclusive collapsed): above / below / range / exact."""
    return {k.removesuffix("_incl") for k in comparator_kinds(m)}


# ---------------------------------------------------------------- structural facets
# Facets say *what kind of contract* a market is. Two markets with the same words but different
# facets (spread vs team total, nominee vs VP, Nov 28 vs Nov 30) are different contracts.
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_MD_RE = re.compile(
    r"(?:(before|by|until|through|prior to)\s+)?\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b"
    r"|(?:(before|by|until|through|prior to)\s+)?\b(?:20\d\d)-(\d\d)-(\d\d)\b",
    re.I,
)


def _key(m: dict) -> tuple:
    return (m.get("event_title"), m.get("title"), m.get("outcome"))


def _doc(m: dict) -> str:
    return " | ".join(x for x in (m.get("event_title"), m.get("title"), m.get("outcome")) if x)


def month_days(m: dict) -> list[tuple[int, int, bool]]:
    """(month, day, is_deadline) for every month-day in the event title / title / outcome."""
    return list(_month_days(_key(m)))


@lru_cache(maxsize=400_000)
def _month_days(key: tuple) -> tuple:
    out = []
    for g in _MD_RE.finditer(_doc({"event_title": key[0], "title": key[1], "outcome": key[2]})):
        if g.group(2):
            out.append((_MONTHS[g.group(2).lower()[:3]], int(g.group(3)), bool(g.group(1))))
        else:
            out.append((int(g.group(5)), int(g.group(6)), bool(g.group(4))))
    return tuple(out)


def _doy(month: int, day: int) -> int:
    try:
        return datetime(2001, month, day).timetuple().tm_yday
    except ValueError:
        return (month - 1) * 31 + day


def _dates_conflict(a: dict, b: dict) -> bool:
    da, db = month_days(a), month_days(b)
    if not da or not db:
        return False
    for ma, xa, dla in da:
        for mb, xb, dlb in db:
            tol = 1 if (dla and dlb) else 0
            gap = abs(_doy(ma, xa) - _doy(mb, xb))
            gap = min(gap, 365 - gap)  # Dec 31 and Jan 1 are one day apart
            if gap <= tol:
                return False
    return True


US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida", "georgia",
    "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "wisconsin", "wyoming",
}
_STATE_RE = re.compile(r"\b(" + "|".join(sorted(US_STATES, key=len, reverse=True)) + r")\b", re.I)
_POLITICS_RE = re.compile(r"caucus|primary|primaries|senate|governor|gubernatorial|election|nominee|delegate|presidential", re.I)
_CITY_RE = re.compile(r"\b(?:in|at) ((?:[A-Z][\w.'-]*)(?: (?:[A-Z][\w.'-]*|of|de|la))*)(?= on\b| for\b| by\b| before\b|\?|\s*$|,)")
_CITY_ALIAS = {"nyc": "new york city", "new york": "new york city", "la": "los angeles", "sf": "san francisco"}


def locations(m: dict) -> set[str]:
    """Places the contract is about: 'temperature in <City>', 'snow in <City>', US state in a political race."""
    return set(_locations(m.get("event_title"), m.get("title")))


@lru_cache(maxsize=400_000)
def _locations(event_title, title) -> frozenset:
    text = " | ".join(x for x in (event_title, title) if x)
    out = {_CITY_ALIAS.get(c.lower(), c.lower()) for c in _CITY_RE.findall(text)}
    if _POLITICS_RE.search(text):
        out |= {x.lower() for x in _STATE_RE.findall(text)}
    return frozenset(out)


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


_STOP_TEAM = {"fc", "afc", "cf", "ac", "as", "sc", "rc", "ca", "cr", "sv", "fk", "club", "de", "la", "the", "cd", "ud", "ssc", "us", "vs"}


def _team_tokens(name: str) -> set[str]:
    toks = (("state" if t == "st" else t) for t in re.findall(r"[a-z0-9]+", _ascii(name).lower()))
    return {t for t in toks if t not in _STOP_TEAM}


def _which_team(name: str, teams: tuple[str, str], abbrs: tuple[str, str] | None = None) -> int | None:
    """0 or 1 for the team in `teams` that `name` refers to; None if unclear. abbrs: the teams' short codes (ORL, WAS)."""
    tn = _team_tokens(name)
    scores = []
    for i, t in enumerate(teams):
        tt = _team_tokens(t)
        sc = len(tn & tt) / len(tn | tt) if tn | tt else 0.0
        if tn and tn <= tt:  # "Raiders" is part of "Las Vegas Raiders"
            sc = max(sc, 0.5)
        if abbrs and abbrs[i].lower() in tn:
            sc = 1.0
        scores.append(sc)
    if max(scores) < 0.5 or scores[0] == scores[1]:
        return None
    return 0 if scores[0] > scores[1] else 1


_ABBR_PAIR = re.compile(r"\b([A-Z0-9]{2,5}) vs\.? ([A-Z0-9]{2,5})\b")


def _abbrs(m: dict) -> tuple[str, str] | None:
    """Kalshi's 'ORL vs WAS' short codes, in the same order as teams(m)."""
    mt = _ABBR_PAIR.search(m.get("event_title") or m.get("title") or "")
    return (mt.group(1), mt.group(2)) if mt else None


_MD_TAIL = re.compile(r"\s*\((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[^)]*\)\s*$", re.I)
_ABBR_TAIL = re.compile(r"\s+[A-Z0-9]{2,5} vs\.? [A-Z0-9]{2,5}\s*$")


_PU_GAME = re.compile(r"^polyus:[a-z0-9]+-[a-z0-9]+-([a-z0-9]+)-([a-z0-9]+)-20\d\d-(\d\d)-(\d\d)(?:[.-]|$)")
_PU_EVENT = re.compile(r"\bevent ([^?]+?) vs\.? ([^?]+?) scheduled for\b")
_PU_IN = re.compile(r"\b(?:total )?in ([^?]+?) vs\.? ([^?]+?)(?: be (?:more|over|under|less)\b|\?|$)")


def teams(m: dict) -> tuple[str, str] | None:
    """The two sides of a head-to-head game, in the venue's own order."""
    return _teams(m.get("event_title") or m.get("title") or "")


@lru_cache(maxsize=400_000)
def _teams(ev: str) -> tuple[str, str] | None:
    sp = _PU_SPREAD.match(ev)
    if sp:  # the title names both teams in full ("cover -1.5 vs the Arsenal FC"); the tail only has short codes
        return sp.group(1).strip(), sp.group(3).strip()
    pu = _PU_EVENT.search(ev) or _PU_IN.search(ev)  # Polymarket US: "...event A vs B scheduled for..." / "...in A vs. B?"
    if pu:
        return pu.group(1).strip(), pu.group(2).strip()
    mt = re.match(r"^\s*(.+?)\s+vs\.?\s+(.+?)\s*$", ev)
    if not mt:
        return None
    left, right = mt.group(1), re.split(r":| - ", mt.group(2))[0]
    right = _ABBR_TAIL.sub("", _MD_TAIL.sub("", right)).strip()
    right = _MD_TAIL.sub("", _ABBR_TAIL.sub("", right)).strip()
    return (left.strip(), right) if left and right else None


_K_SPREAD = re.compile(r"^(.+?) wins by (?:over|more than) ([\d.]+)", re.I)
_P_SPREAD = re.compile(r"^spread:\s*(.+?)\s*\(([+-]?[\d.]+)\)", re.I)
_K_SCORE = re.compile(r"^(?:final score|will the (?:1st|first) half score be)?\s*(.+?) wins (?:1h )?(\d+)\s*-\s*(\d+)", re.I)
_P_SCORE = re.compile(r"^exact score:\s*(.+?)\s+(\d+)\s*-\s*(\d+)\s+(.+?)\??$", re.I)


_PU_SPREAD = re.compile(r"^will (?:the )?(.+?) cover ([+-]?[\d.]+) vs\.? (?:the )?(.+?) in ", re.I)


def _pu_spread(m: dict) -> tuple[str, float] | None:
    """Polymarket US 'Will the ORL Magic cover -3.5 vs the WAS Wizards': the side's own sign is in `outcome`."""
    mt = _PU_SPREAD.match(m.get("title") or "")
    if not mt:
        return None
    try:
        line, side = float(mt.group(2)), float((m.get("outcome") or "").replace("+", ""))
    except ValueError:
        return None
    return (mt.group(1) if side == line else mt.group(3)), side


def _spread(m: dict) -> tuple[str, float] | None:
    t = m.get("title") or ""
    pu = _pu_spread(m)
    if pu:
        return pu
    for pat in (_K_SPREAD, _P_SPREAD):
        mt = pat.match(t)
        if mt:
            return mt.group(1), float(mt.group(2))
    return None


def _to_other(gx, abx, i, gy, aby) -> int | None:
    """Index of the team in game y that is team i of game x (best token overlap, or the short code)."""
    tx = _team_tokens(gx[i])
    scores = []
    for j, t in enumerate(gy):
        ty = _team_tokens(t)
        sc = len(tx & ty) / len(tx | ty) if tx | ty else 0.0
        if tx and ty and (tx <= ty or ty <= tx):
            sc = max(sc, 0.5)
        if (abx and abx[i].lower() in ty) or (aby and aby[j].lower() in tx):
            sc = 1.0
        scores.append(sc)
    if max(scores) < 0.5 or scores[0] == scores[1]:
        return None
    return 0 if scores[0] > scores[1] else 1


def _same_side(x: dict, y: dict, nx: str, ny: str) -> bool | None:
    """Do name nx (in x's own game) and ny (in y's own game) point at the same team? None if unclear."""
    gx, gy = teams(x), teams(y)
    if not gx or not gy:
        return None
    ix, iy = _which_team(nx, gx, _abbrs(x)), _which_team(ny, gy, _abbrs(y))
    if ix is None or iy is None:
        return None
    jx = _to_other(gx, _abbrs(x), ix, gy, _abbrs(y))
    return None if jx is None else jx == iy


def side_conflict(a: dict, b: dict) -> str | None:
    """Spread on the opposite team, or an exact score with the sides swapped. a/b may be either venue."""
    g = same_game(a, b)
    if g is not None:  # structurally the same game: the side is known exactly
        return None if g["same_side"] else "The two sides name different teams."
    for x, y in ((a, b), (b, a)):
        tm = teams(y)
        if not tm:
            continue
        sx, sy = _spread(x), _spread(y)
        if sx and sy:
            same_side = _same_side(x, y, sx[0], sy[0])
            kalshi_style = _K_SPREAD.match(x.get("title") or "")
            if kalshi_style and sy[1] > 0:  # "B (+N)" is the complement of "A wins by over N", not the same contract
                return "Spread side is the complement (the other team plus the line)."
            if same_side is False:
                return "Spread is on opposite teams."
        sc = _K_SCORE.match(x.get("title") or x.get("outcome") or "")
        pc = _P_SCORE.match(y.get("title") or "")
        if sc and pc:
            win = _which_team(sc.group(1), tm, _abbrs(y))
            if win is not None:
                p_goals = (int(pc.group(2)), int(pc.group(3)))[win]
                if p_goals != int(sc.group(2)):
                    return "Exact score has the teams in the opposite order."
    return _subject_conflict(a, b)


_OUTCOME_PREFIX = re.compile(r"^(?:reg(?:ulation)? time|1h|first half|2h|second half)\s*:\s*", re.I)


def _code_side(x: dict, y: dict) -> bool | None:
    """Same team by short code: Kalshi's ticker suffix (…-UCLA) against Polymarket US's id suffix (….ucla). Only when both
    venues' code sets for the game agree, otherwise None (a different spelling must not read as a different team)."""
    for k, u in ((x, y), (y, x)):
        ref = str(u.get("ref") or "")
        g = _PU_GAME.match(ref)
        ab = _abbrs(k)
        if not g or not ab or not str(k.get("ref") or "").startswith("kalshi:"):
            continue
        codes = {g.group(1), g.group(2)}
        kcode = re.sub(r"\d+$", "", re.split(r"[-]", str(k["ref"]))[-1]).lower()
        ucode = re.split(r"[.-]", ref)[-1]
        if codes == {a.lower() for a in ab} and kcode in codes and ucode in codes:
            return kcode == ucode
    return None


def _subject_conflict(a: dict, b: dict) -> str | None:
    """'Valencia first' vs 'Osasuna first': both name a team of the same game, and it is a different one."""
    oa, ob = _OUTCOME_PREFIX.sub("", a.get("outcome") or ""), _OUTCOME_PREFIX.sub("", b.get("outcome") or "")
    same = _same_side(a, b, oa, ob) if oa and ob else None
    if same is None:
        same = _code_side(a, b)
    return "The two sides name different teams." if same is False else None


_KINDS = [
    ("relegation", re.compile(r"\brelegat|\blast place\b|\bbottom \d", re.I)),
    ("btts", re.compile(r"both teams to score|\bbtts\b", re.I)),
    ("draw", re.compile(r"\bdraw\b|\bties?\b|\bneither\b", re.I)),
    ("team_total", re.compile(r"team total|points scored|goals scored|(?:scores?|records?) (?:over|above|more than)", re.I)),
    ("game_total", re.compile(r"\bo/u\b|over/under|\btotals?\b(?! (?:rushing|passing|receiving))", re.I)),
    ("spread", re.compile(r"\bspread\b|wins by (?:over|more than)|\bcover [+-]?\d", re.I)),
    ("correct_score", re.compile(r"correct score|exact score|final score", re.I)),
    ("first_scorer", re.compile(r"(?:first|1st) (?:goal ?scorer|touchdown|basket|scorer|team to score|goal)|score the first", re.I)),
    ("goals_assists", re.compile(r"goals? ?\+ ?assists", re.I)),
    ("top_n", re.compile(r"\btop[- ]\d+\b(?! (?:AI|global|us|netflix))|finish(?:es)? in the top", re.I)),
    ("qualify", re.compile(r"\b(?:reach|qualif\w*|make the|advance to|advance)\b", re.I)),
    ("matchup", re.compile(r"\bbeat\b|\bmatchup\b|\bhead[- ]to[- ]head\b|\bvs\.? \w+ - ", re.I)),
    ("anytime_scorer", re.compile(r"anytime (?:goal ?scorer|touchdown|scorer)", re.I)),
    ("stat_leader", re.compile(r"top (?:goal ?scorer|scorer|assist)|golden boot|most (?:goals|assists|points)|(?:assists|goals|scoring) leader", re.I)),
    ("moneyline", re.compile(r"^(?:will )?[^:?]+? (?:wins?|to win)(?: on \d{4}-\d{2}-\d{2})?\??$", re.I)),
    ("champion", re.compile(r"\bchampion\b|\bwinner\b|win the .*(?:league|cup|title|trophy)", re.I)),
]
_ROLES = [
    ("declare", re.compile(r"\bdeclare\b|\bannounce\w*\b[^?]*\brun\b|\brun for\b", re.I)),
    ("vp", re.compile(r"\bvice\b|\bvp\b", re.I)),
    ("finalist", re.compile(r"\bfinalists?\b", re.I)),
    ("election_winner", re.compile(r"presidential election(?: winner)?\b|win the 20\d\d (?:us |u\.s\. )?presidential election|election winner", re.I)),
    ("state_contest", re.compile(r"\bprimary\b|\bcaucus\b", re.I)),
    ("nominee", re.compile(r"\bnominee\b|\bnomination\b", re.I)),
]
_COMPETITIONS = [
    ("champions league", re.compile(r"champions league|\bucl\b", re.I)),
    ("europa league", re.compile(r"europa league|conference league", re.I)),
    ("premier league", re.compile(r"premier league|\bepl\b", re.I)),
    ("serie a", re.compile(r"\bserie a\b", re.I)),
    ("la liga", re.compile(r"\bla liga\b", re.I)),
    ("bundesliga", re.compile(r"\bbundesliga\b", re.I)),
    ("ligue 1", re.compile(r"\bligue 1\b", re.I)),
    ("liga mx", re.compile(r"\bliga mx\b", re.I)),
    ("mls", re.compile(r"\bmls\b", re.I)),
]
_PLACEHOLDER = re.compile(r"\b(?:Team|Player|Person|Candidate|Option|Club|Country|Actor|Actress|Movie|Song|Artist|Company|School|Brand|Model) [A-Z]{1,2}\b")
_HALF_RE = re.compile(r"\b(?:1st|first|2nd|second) half\b|\b[12]h\b|\bhalf-?time\b", re.I)


def facets(m: dict) -> dict[str, str]:
    """Contract-type facets that are stated explicitly; absent keys mean 'not stated'."""
    return dict(_facets(_key(m)))


@lru_cache(maxsize=400_000)
def _facets(key: tuple) -> tuple:
    text = _doc({"event_title": key[0], "title": key[1], "outcome": key[2]})
    out: dict[str, str] = {}
    for name, pat in _KINDS:
        if pat.search(text if name != "moneyline" else (key[1] or "")):
            out["kind"] = name
            break
    if re.search(r"\b(?:max(?:imum)?|highest|high)\b", text, re.I):
        out["extreme"] = "high"
    if re.search(r"\b(?:min(?:imum)?|lowest|low)\b", text, re.I):
        out["extreme"] = "low" if "extreme" not in out else "both"
    wx = {w for w in ("rain", "snow", "hail") if re.search(rf"\b{w}", text, re.I)}
    if len(wx) == 1:
        out["precip"] = wx.pop()
    if re.search(r"\bwomen'?s\b", text, re.I):
        out["gender"] = "women"
    elif re.search(r"\bmen'?s\b", text, re.I):
        out["gender"] = "men"
    for name, pat in _ROLES:
        if pat.search(text):
            out["role"] = name
            break
    comps = [name for name, pat in _COMPETITIONS if pat.search(text)]
    if len(comps) == 1:
        out["competition"] = comps[0]
    if re.search(r"\bglobal\b", text, re.I):
        out["region"] = "global"
    hm = _HALF_RE.search(text)
    out["period"] = ("1h" if re.match(r"1|first|half", hm.group(0), re.I) else "2h") if hm else "full"
    out.update(_extra_facets(text))
    return tuple(out.items())


_ORD = {w: str(i + 1) for i, w in enumerate("first second third fourth fifth sixth seventh eighth ninth tenth".split())}
_RANK_RE = re.compile(
    r"(?:#(\d+)|\b(\d+)(?:st|nd|rd|th)|\b(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth))\s+(?:overall\s+)?(?:pick|place|finish)"
    r"|\bpicked\s+(?:(\d+)(?:st|nd|rd|th)|(first|second|third|fourth|fifth))\b", re.I)
_STAT_RE = re.compile(r"\b(receiving|rushing|passing|scrimmage)\s+(yards|touchdowns|tds?|completions|attempts)\b", re.I)
_CONF_RE = re.compile(r"(?:\bin the |^|\| )(ACC|SEC|Big Ten|Big 12|Pac-12|AAC|MAC|Mountain West|Sun Belt)\b(?! Champ)")
_SUFFIX_RE = re.compile(r"\b(?:Jr|Sr|II|III|IV)\b")
_OFFICES = [("senate", re.compile(r"\bsenat", re.I)), ("governor", re.compile(r"\bgovernor|gubernatorial", re.I)),
            ("president", re.compile(r"\bpresiden(?:t|tial|cy)\b", re.I))]
_QUALIFIERS = [
    ("de_facto", re.compile(r"\bde facto\b", re.I)),
    ("exit", re.compile(r"\bout as\b|\bleave\b|\bresign|\bstep down", re.I)),
    ("single", re.compile(r"(?:song|single)", re.I)),  # "release a new song" is not "release a new album"
    ("nominate", re.compile(r"\bnominate[sd]?\b", re.I)),
    ("daterange", re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}(?:,? 20\d\d)?\s*(?:-|–|and|to)\s*(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? )?\d{1,2}\b", re.I)),
    ("announce", re.compile(r"\bannounce[sd]?\b", re.I)),  # "announces an IPO" is not "IPOs"  # "Trump nominates X" is not "X is the ambassador"
]
_HORIZONS = [("week", re.compile(r"\bthis week\b", re.I)), ("month", re.compile(r"\bthis month\b", re.I)), ("end", re.compile(r"\bend of\b", re.I))]


_PROP_RE = re.compile(
    r"(?:\d+\+|at least \d+(?:\.\d+)?|over \d+(?:\.\d+)?)\s+(?:total |combined )?"
    r"(points, rebounds,? and assists|three-point field goals(?: made)?|threes|3-pointers|rebounds|assists|steals|blocks|points|receptions|touchdowns|goals|saves|shots)", re.I)
_PROP_CANON = {"points, rebounds, and assists": "pra", "points, rebounds and assists": "pra", "three-point field goals": "threes",
               "three-point field goals made": "threes", "3-pointers": "threes"}
_SEGMENT_RE = re.compile(r"\b(?:map|game|set|round|period) (\d+)\b", re.I)


def _extra_facets(text: str) -> dict[str, str]:
    """Narrow qualifiers that turn a contract into a different one (2nd pick vs 1st, Trump Jr., Senate vs President)."""
    out: dict[str, str] = {}
    m = _RANK_RE.search(text)
    if m:
        g = [x for x in m.groups() if x]
        out["rank"] = _ORD.get(g[0].lower(), g[0])
    m = _STAT_RE.search(text)
    if m:
        out["stat"] = f"{m.group(1).lower()} {m.group(2).lower().replace('tds', 'touchdowns').replace('td', 'touchdowns').replace('touchdownss', 'touchdowns')}"
    m = _PROP_RE.search(text)
    if m and "stat" not in out:
        w = m.group(1).lower()
        out["stat"] = _PROP_CANON.get(w, w)
    m = _SEGMENT_RE.search(text)
    if m:
        out["segment"] = f"{m.group(0).split()[0].lower()}{m.group(1)}"  # "wins map 1" is not the series winner
    m = _CONF_RE.search(text)
    if m:
        out["conference"] = m.group(1)
    m = re.search(r"#(\d+)\b", text)
    if m:
        out["hashrank"] = m.group(1)  # "#2 Netflix movie" is not "the top Netflix movie"
    out["suffix"] = ",".join(sorted({x for x in _SUFFIX_RE.findall(text)}))
    offices = {n for n, pat in _OFFICES if pat.search(text)}
    if offices:
        out["office"] = ",".join(sorted(offices))
    for name, pat in _QUALIFIERS:
        if pat.search(text):
            out[name] = "yes"
    if "de_facto" not in out and re.search(r"\bhead of (?:state|government)\b", text, re.I):
        out["head_of_state"] = "yes"  # "head of state" is not simply "leader"
    if re.search(r"spotify|netflix|billboard|box office|app store|youtube|chart", text, re.I):
        out["us_chart"] = "yes" if re.search(r"\bUS\b|\bU\.S\.|\bUSA\b", text) else ""
    for name, pat in _HORIZONS:
        if pat.search(text):
            out["horizon"] = name
            break
    return out


FACET_MSG = {
    "kind": "Different contract type",
    "role": "Different office or award stage",
    "competition": "Different competition",
    "region": "Different chart or region",
    "period": "Different period of the game",
    "extreme": "Highest vs lowest",
    "gender": "Men's vs women's",
    "team": "Different teams or school",
    "entity": "Different named entities",
}


_SUFFIXED = re.compile(r"\b([A-Z][\w'-]+) (?:St\.?|State)\b")


def _team_conflicts(a: dict, b: dict) -> list[tuple[str, str]]:
    """Michigan vs Michigan St., or a head-to-head with a different opponent."""
    out = []
    ta, tb = _suffixed(a), _suffixed(b)
    na, nb = _ascii(_doc(a)).lower(), _ascii(_doc(b)).lower()
    for x in ta ^ tb:
        other = nb if x in ta else na
        if re.search(rf"\b{re.escape(x)}\b", other):
            out.append((f"{x} State" if x in ta else x, x if x in ta else f"{x} State"))
    for pre in _prefixed(a) ^ _prefixed(b):  # Mexico vs New Mexico
        base = pre.split(" ", 1)[1]
        other = nb if pre in _prefixed(a) else na
        if re.search(rf"(?<!new )(?<!north )(?<!south )(?<!west )(?<!east )\b{re.escape(base)}\b", other):
            out.append((pre, base))
    pa, pb = teams(a), teams(b)
    if pa and pb:
        aa, ab_ = _abbrs(a), _abbrs(b)
        ta_, tb_ = [(_team_tokens(t), aa[i].lower() if aa else None) for i, t in enumerate(pa)], [(_team_tokens(t), ab_[i].lower() if ab_ else None) for i, t in enumerate(pb)]
        def same(x, y):
            return bool(x[0] and y[0] and (x[0] <= y[0] or y[0] <= x[0] or (x[1] and x[1] in y[0]) or (y[1] and y[1] in x[0])))
        def covered(xs, ys):
            return all(any(same(x, y) for y in ys) for x in xs)
        if not (covered(ta_, tb_) and covered(tb_, ta_)):
            out.append((" vs ".join(pa), " vs ".join(pb)))
    return out


@lru_cache(maxsize=400_000)
def _suffixed_key(key: tuple) -> frozenset:
    return frozenset(_ascii(x).lower() for x in _SUFFIXED.findall(" | ".join(k for k in key if k)))


_PREFIXED = re.compile(r"\b((?:New|North|South|East|West) [A-Z][a-z]+)\b")


def _prefixed(m: dict) -> set[str]:
    return {_ascii(x).lower() for x in _PREFIXED.findall(_doc(m))}


def _suffixed(m: dict) -> set[str]:
    return set(_suffixed_key(_key(m)))


_NAME_RE = re.compile(r"(?<![.?!:] )(?<!^)\b[A-Z][\w'-]{3,}")
_GENERIC_NAME = {"tie", "draw", "other", "will", "what", "who", "which", "when", "how", "before", "after", "spread", "total", "exact", "score", "final", "yes", "the"}


@lru_cache(maxsize=400_000)
def _names(title: str | None, outcome: str | None) -> frozenset:
    """Capitalised words in the title (not sentence-initial) plus the outcome: who or what the contract is about."""
    text = _ascii(" ".join(x for x in (title, outcome) if x))
    toks = {w.lower().strip("'-") for w in _NAME_RE.findall(text)}
    toks |= {w.lower() for w in re.findall(r"\b[A-Z][\w'-]{3,}\b", _ascii(outcome or ""))}
    return frozenset(t for t in toks if t not in _GENERIC_NAME)


def _entity_conflict(a: dict, b: dict) -> tuple[str, str] | None:
    """Each side names someone/something the other never mentions ('Taylor Swift' meets the Pope vs 'Trump' does)."""
    na, nb = _names(a.get("title"), a.get("outcome")), _names(b.get("title"), b.get("outcome"))
    ta, tb = _ascii(_doc(a)).lower(), _ascii(_doc(b)).lower()
    ua = {t for t in na - nb if not re.search(rf"\b{re.escape(t[:5])}", tb)}  # prefix: presidency ~ presidential
    ub = {t for t in nb - na if not re.search(rf"\b{re.escape(t[:5])}", ta)}
    if ua and ub:
        return ", ".join(sorted(ua)), ", ".join(sorted(ub))
    return None


_PU_PERIOD = re.compile(r"-(?:(\d)q|q(\d)|(\d)h|(fh)|(sh))(?=[-.]|$)")


def _pu_period(m: dict) -> str | None:
    """Polymarket US spreads/totals for one quarter or half share the full game's title; only the id says which."""
    ref = str(m.get("ref") or "")
    if not ref.startswith("polyus:"):
        return None
    g = _PU_PERIOD.search(ref.split(":", 1)[1])
    if not g:
        return None
    q, q2, h, fh, sh = g.groups()
    return {"fh": "1h", "sh": "2h"}.get(fh or sh or "", f"q{q or q2}" if (q or q2) else f"{h}h")


def facet_conflicts(a: dict, b: dict) -> list[tuple[str, str, str]]:
    """[(facet, a_value, b_value)] where both sides state a facet and they differ."""
    fa, fb = dict(facets(a)), dict(facets(b))
    for f, m in ((fa, a), (fb, b)):
        if _pu_period(m):
            f["period"] = _pu_period(m)
    out = [(k, fa[k], fb[k]) for k in ("kind", "role", "competition", "period", "extreme", "gender", "precip", "rank", "stat", "horizon") if k in fa and k in fb and fa[k] != fb[k] and "both" not in (fa[k], fb[k])]
    for k in ("suffix", "conference", "segment", "de_facto", "exit", "nominate", "single", "announce", "hashrank", "daterange", "head_of_state", "us_chart"):  # one-sided counts: "Trump" is not "Trump Jr.", "leader" is not "de facto leader"
        if fa.get(k, "") != fb.get(k, ""):
            out.append((k, fa.get(k, "") or "none", fb.get(k, "") or "none"))
    oa, ob = set(fa.get("office", "").split(",")) - {""}, set(fb.get("office", "").split(",")) - {""}
    if oa and ob and not oa & ob:
        out.append(("office", fa["office"], fb["office"]))
    one_sided = {"goals_assists", "first_scorer", "qualify", "top_n", "matchup"}  # narrower than a plain win/total
    if fa.get("kind") != fb.get("kind") and (one_sided & {fa.get("kind"), fb.get("kind")}) and ("kind" in fa) != ("kind" in fb):
        out.append(("kind", fa.get("kind", "plain"), fb.get("kind", "plain")))
    if ("role" in fa) != ("role" in fb) and "finalist" in (fa.get("role"), fb.get("role")):
        out.append(("role", fa.get("role", "winner"), fb.get("role", "winner")))  # "finalist" vs a plain win
    if bool(_PLACEHOLDER.search(_doc(a))) != bool(_PLACEHOLDER.search(_doc(b))):
        out.append(("outcome", "placeholder", "named"))
    if ("region" in fa) != ("region" in fb):
        out.append(("region", fa.get("region", "other"), fb.get("region", "other")))
    game = same_game(a, b)  # same league, local date and teams (games.py): the date/team wording may differ
    if not game:
        out += [("team", *c) for c in _team_conflicts(a, b)]
    ent = None if (teams(a) and teams(b)) else _entity_conflict(a, b)  # games are checked team by team
    if ent:
        out.append(("entity", *ent))
    la, lb = locations(a), locations(b)
    if bool(la) != bool(lb) and not (_POLITICS_RE.search(_doc(a)) or _POLITICS_RE.search(_doc(b))):
        out.append(("location", ", ".join(sorted(la)) or "none", ", ".join(sorted(lb)) or "none"))  # "in Tampa" vs the whole US
    elif la and lb and not la & lb:
        out.append(("location", ", ".join(sorted(la)), ", ".join(sorted(lb))))
    if not game and _dates_conflict(a, b):  # Polymarket US states the UTC date; the game's local date is in its id
        out.append(("date", ", ".join(f"{m}/{d}" for m, d, _ in month_days(a)), ", ".join(f"{m}/{d}" for m, d, _ in month_days(b))))
    return out


def compare(a: dict, b: dict) -> list[dict]:
    """Structured differences that could make two 'same' markets resolve differently.

    a / b are market dicts with keys: title, outcome, rules (or full_rules), sources, close_time.
    """
    ta, tb = a.get("rules") or a.get("full_rules") or "", b.get("rules") or b.get("full_rules") or ""
    aa, ab = analyze(ta, a.get("sources")), analyze(tb, b.get("sources"))
    out: list[dict] = []

    def add(code, severity, message, va=None, vb=None):
        out.append({"code": code, "severity": severity, "message": message, "a": va, "b": vb})

    da, db = _parse_dt(a.get("close_time")), _parse_dt(b.get("close_time"))
    if da and db:
        hours = abs((da - db).total_seconds()) / 3600
        if hours > 24:
            # Venues stamp "close" days after the real event (Kalshi games +2d, awards +1-3 weeks), so up to a month is
            # noise; a real deadline mismatch shows up as YEAR_DIFF / SCOPE_DIFF (date) from the titles instead.
            add(
                "CLOSE_TIME_DIFF",
                "high" if hours > 24 * 30 else "low",
                f"Close times differ by {hours / 24:.1f} days.",
                a.get("close_time"),
                b.get("close_time"),
            )

    na, nb = headline_numbers(a), headline_numbers(b)
    if na and nb and not set(na) & set(nb):
        add("THRESHOLD_DIFF", "high", "Headline thresholds do not match.", na, nb)

    ca, cb = comparators(a), comparators(b)
    if ca and cb and ca != cb:
        add("COMPARATOR_DIFF", "high", "One contract is above/below/range/exact where the other is not (e.g. 'above 4.3%' vs '4.3%').", sorted(ca), sorted(cb))
    elif ca and ca == cb:
        ka, kb = comparator_kinds(a), comparator_kinds(b)
        if ka != kb:
            add("INCLUSIVITY_DIFF", "low", "One side counts the threshold itself ('at least', '60+'), the other needs to be strictly past it.", sorted(ka), sorted(kb))

    ya, yb = headline_years(a), headline_years(b)
    if ya and yb and not ya & yb:
        add("YEAR_DIFF", "high", "Titles name different years.", sorted(ya), sorted(yb))

    for facet, va, vb in facet_conflicts(a, b):
        add("SCOPE_DIFF", "high", f"{FACET_MSG.get(facet, 'Different ' + facet)} ({facet}): {va} vs {vb}.", va, vb)
    why = side_conflict(a, b)
    if why:
        add("SIDE_DIFF", "high", why)

    sa = _source_tokens(a.get("sources") or [], aa.urls) | _source_tokens(aa.named_sources, [])
    sb = _source_tokens(b.get("sources") or [], ab.urls) | _source_tokens(ab.named_sources, [])
    if sa and sb and not _sources_overlap(sa, sb, _source_names(a.get("sources") or []), _source_names(b.get("sources") or []), ta, tb):
        game = bool(teams(a) or teams(b))  # a game's result is the official score whichever site reports it
        add("SOURCE_DIFF", "low" if game else "medium", "Resolution sources share nothing in common.", sorted(sa)[:8], sorted(sb)[:8])
    elif bool(sa) != bool(sb):
        add("SOURCE_DIFF", "low", "Only one side names a resolution source.", sorted(sa)[:8], sorted(sb)[:8])

    if aa.timezones and ab.timezones and not {_canon_tz(t) for t in aa.timezones} & {_canon_tz(t) for t in ab.timezones}:
        add("TIMEZONE_DIFF", "medium", "Deadlines are stated in different timezones.", aa.timezones, ab.timezones)

    fa = {f.code: f for f in aa.flags if f.severity in ("high", "medium")}
    fb = {f.code: f for f in ab.flags if f.severity in ("high", "medium")}
    game = bool(teams(a) or teams(b))
    for code in sorted(set(fa) ^ set(fb)):
        if game and code == "NO_SOURCE":  # a game's result is the official score; Polymarket US names no source at all
            continue
        side = "a" if code in fa else "b"
        f = fa.get(code) or fb[code]
        add(
            "ASYMMETRIC_RISK",
            "medium",
            f"Only side {side.upper()} has {code}: {f.message}",
            code if side == "a" else None,
            code if side == "b" else None,
        )

    out.sort(key=lambda d: SEVERITY_ORDER[d["severity"]])
    return out
