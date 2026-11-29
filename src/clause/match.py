"""Cross-venue market matching: candidate pairs via TF-IDF over titles, gated by dates and thresholds."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable

from .diff import _PU_GAME, _abbrs, _parse_dt, month_days, comparator_kinds, comparators, facet_conflicts, headline_numbers, headline_years, side_conflict, teams
from .games import game_key, same_game

STOP = set(
    """will the a an of in on at to by for be is are was were and or if this that market markets resolve resolves
    yes no than who what which when how any its it with from as vs v versus game games win wins winner happen
    does do did there their his her they he she new next""".split()
)
SYNONYMS = {
    "btc": "bitcoin", "eth": "ethereum", "sol": "solana", "xrp": "ripple", "doge": "dogecoin",
    "gop": "republican", "republicans": "republican", "dem": "democrat", "democrats": "democrat",
    "democratic": "democrat", "us": "usa", "u.s.": "usa", "america": "usa", "potus": "president",
    "fomc": "fed", "federal": "fed", "nyc": "newyork", "ny": "newyork",
}
_TOKEN_RE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?[kmb%]?(?![a-z])|[a-z][a-z0-9'&]*")


def _num_token(raw: str) -> str:
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}
    s = raw.lstrip("$").replace(",", "")
    unit = s[-1] if s and s[-1] in "kmb%" else ""
    s = s.rstrip("kmb%")
    try:
        v = float(s) * mult.get(unit, 1)
    except ValueError:
        return raw
    return "#" + (f"{v:g}" + ("%" if unit == "%" else ""))


def tokenize(text: str) -> list[str]:
    out = []
    for raw in _TOKEN_RE.findall((text or "").lower().replace("new york", "newyork")):
        if raw[0].isdigit() or raw[0] == "$":
            out.append(_num_token(raw))
            continue
        t = raw.strip(".'&-").removesuffix("'s")
        t = SYNONYMS.get(t, t)
        if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        if t and t not in STOP and len(t) > 1:
            out.append(t)
    return out


def game_token(m: dict) -> str:
    """One shared token for every market on the same game ('gmorlwas1128'): Kalshi names the teams 'Orlando' and
    Polymarket US 'Magic', but both carry the short codes and the date, so this ties the two venues' markets together."""
    ref = str(m.get("ref") or "")
    g = _PU_GAME.match(ref)
    if g:
        codes, md = sorted((g.group(1), g.group(2))), g.group(3) + g.group(4)
    else:
        ab, days = _abbrs(m), month_days(m)
        if not ab or not days:
            return ""
        codes, md = sorted(a.lower() for a in ab), f"{days[0][0]:02d}{days[0][1]:02d}"
    return "gm" + "".join(re.sub(r"[^a-z0-9]", "", c.lower()) for c in codes) + md


_PU_BOILER = re.compile(r"^who will win in the upcoming \w+ event |\s+scheduled for .*$", re.I)


def doc_text(m: dict) -> str:
    title = _PU_BOILER.sub("", m.get("title") or "") or None  # Polymarket US moneyline boilerplate
    text = " ".join(x for x in (m.get("event_title"), title, m.get("outcome")) if x)
    gt = game_token(m)
    return f"{text} {gt} {gt}" if gt else text


def match_id(kalshi_ref: str, poly_ref: str) -> str:
    return "m_" + hashlib.sha1(f"{kalshi_ref}|{poly_ref}".encode()).hexdigest()[:16]


def _vector(tokens: list[str], idf: dict[str, float]) -> tuple[dict[str, float], float]:
    tf = Counter(tokens)
    vec = {t: (1 + math.log(c)) * idf.get(t, 0.0) for t, c in tf.items()}
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return vec, norm


def _date_factor(a: dict, b: dict) -> float:
    gt = game_token(a)
    if (gt and gt == game_token(b)) or same_game(a, b):
        return 1.0  # same game on the same day: venues stamp "close" days after it, so the gap says nothing
    da, db = _parse_dt(a.get("close_time")), _parse_dt(b.get("close_time"))
    if not da or not db:
        return 0.9
    days = abs((da - db).total_seconds()) / 86400
    if days <= 3:
        return 1.0
    return max(0.5, 1 - (days - 3) / 60)


def _number_factor(a: dict, b: dict) -> float:
    na, nb = headline_numbers(a), headline_numbers(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.85
    if na == nb:
        return 1.0
    if sorted(na) == sorted(nb):
        return 0.8  # same numbers, different order: "1-0" vs "0-1"
    return 0.6 if set(na) & set(nb) else 0.45


STRUCT_PENALTY = 0.35  # per structural conflict (different contract type, side, place or day)


def structure_factor(a: dict, b: dict) -> float:
    """1.0 unless the two markets are visibly different contracts despite similar wording."""
    n = len(facet_conflicts(a, b)) + (1 if side_conflict(a, b) else 0)
    ya, yb = headline_years(a), headline_years(b)
    n += bool(ya and yb and not ya & yb)  # "before 2027" vs "before 2028"
    ca, cb = comparators(a), comparators(b)
    if bool(ca) != bool(cb) and headline_numbers(a) and set(headline_numbers(a)) == set(headline_numbers(b)) and not (teams(a) or teams(b)):
        n += 1  # "above 3.1%" vs "increase by 3.1%": one side states a direction the other does not
    elif ca and cb:  # above vs between, above vs exactly, and "above 70" vs "70 or more" (they differ at 70 itself)
        n += ca != cb or comparator_kinds(a) != comparator_kinds(b)
    return max(0.05, STRUCT_PENALTY**n)


def pair_score(a: dict, b: dict, text_sim: float) -> float:
    """Final match score from the corpus-level text similarity plus pair-level checks."""
    return text_sim * _date_factor(a, b) * _number_factor(a, b) * structure_factor(a, b)


def find_candidates(
    kalshi: list[dict],
    poly: list[dict],
    min_score: float = 0.75,
    top_k: int = 3,
    progress: Callable[[int, int], None] | None = None,
) -> list[dict]:
    """Return candidate pairs [{kalshi, poly, score, text_sim}] sorted by score desc.

    Head-to-head games are paired by structure first (league, date, teams, side: see games.py); everything else by
    TF-IDF text similarity gated by dates, numbers and contract structure.
    """
    structured = _game_pairs(kalshi, poly)
    seen = {(c["kalshi"]["ref"], c["poly"]["ref"]) for c in structured}
    out = structured + [c for c in _text_candidates(kalshi, poly, min_score, top_k, progress)
                        if (c["kalshi"]["ref"], c["poly"]["ref"]) not in seen]
    out.sort(key=lambda d: -d["score"])
    return out


GAME_SCORE = 0.99  # a structural same-game/same-side match; the rules are still compared before anything is strict


def _game_pairs(kalshi: list[dict], other: list[dict]) -> list[dict]:
    """Same game, same team side: Kalshi 'Pittsburgh wins' <-> Polymarket US 'aec-nhl-tor-pit-….pit'."""
    buckets: dict[tuple, list[dict]] = defaultdict(list)
    for k in kalshi:
        key = game_key(k)
        if key:
            buckets[key].append(k)
    out = []
    for p in other:
        key = game_key(p)
        for k in buckets.get(key, ()) if key else ():
            g = same_game(k, p)
            if g and g["same_side"]:
                out.append({"kalshi": k, "poly": p, "score": GAME_SCORE, "text_sim": 1.0})
    return out


def _text_candidates(kalshi, poly, min_score, top_k, progress) -> list[dict]:
    k_tokens = [tokenize(doc_text(m)) for m in kalshi]
    p_tokens = [tokenize(doc_text(m)) for m in poly]

    df: Counter = Counter()
    for toks in k_tokens + p_tokens:
        df.update(set(toks))
    n_docs = len(k_tokens) + len(p_tokens) or 1
    idf = {t: math.log((1 + n_docs) / (1 + c)) + 1 for t, c in df.items()}

    k_vecs = [_vector(t, idf) for t in k_tokens]
    max_df = max(50, int(0.02 * len(kalshi)))
    index: dict[str, list[int]] = defaultdict(list)
    for i, toks in enumerate(k_tokens):
        for t in set(toks):
            index[t].append(i)

    out = []
    for j, toks in enumerate(p_tokens):
        if progress and j % 2000 == 0:
            progress(j, len(p_tokens))
        if not toks:
            continue
        informative = sorted({t for t in toks if 0 < len(index.get(t, ())) <= max_df}, key=lambda t: -idf[t])[:6]
        if not informative:
            continue
        hits: Counter = Counter()
        for t in informative:
            hits.update(index[t])
        need = 2 if len(informative) >= 2 else 1
        cands = [i for i, c in hits.most_common(300) if c >= need]
        if not cands:
            continue
        pv, pn = _vector(toks, idf)
        scored = []
        for i in cands:
            kv, kn = k_vecs[i]
            sim = sum(w * kv.get(t, 0.0) for t, w in pv.items()) / (pn * kn)
            if sim < min_score * 0.8:
                continue
            score = pair_score(kalshi[i], poly[j], sim)
            if score >= min_score:
                scored.append((score, sim, i))
        scored.sort(reverse=True)
        for score, sim, i in scored[:top_k]:
            out.append({"kalshi": kalshi[i], "poly": poly[j], "score": round(score, 4), "text_sim": round(sim, 4)})
    return out


# ---------------------------------------------------------------- tiers
AUTO_FLOOR = 0.80  # strict automatic tier: measured on the labelled pairs (see tests/test_match_eval.py)
OPEN_STATUSES = {"open", "active"}


def _unknown_side(other: dict) -> bool:
    """A two-team Polymarket moneyline is one market with two outcome tokens; clause can't say which one is 'Yes'."""
    return bool(teams(other)) and not (other.get("outcome") or "").strip() and other.get("venue") != "polyus" \
        and not str(other.get("ref") or "").startswith("polyus:")


def auto_tier(row: dict, kalshi: dict, other: dict, differences: list[dict]) -> dict:
    """Strict automatic tier: every gate except human confirmation.

    Returns {"tier": "strict" | "not_strict", "reasons": [why not]}. Precision over recall: any doubt fails a gate.
    """
    why: list[str] = []
    for d in differences:  # concrete rule differences first: they say *why* two markets differ
        if d["severity"] in ("high", "medium"):
            why.append(f"{d['severity']} difference {d['code']}: {d['message']}")
        elif d["code"] == "INCLUSIVITY_DIFF":
            why.append("INCLUSIVITY_DIFF: one side counts the threshold itself, the other does not")
    score = row.get("score")
    if score is None:
        why.append("the two markets don't look like the same contract (no match found)")
    elif score < AUTO_FLOOR:
        why.append(f"match score {score:.2f} is below the strict floor {AUTO_FLOOR}")
    ka, ko = headline_numbers(kalshi), headline_numbers(other)
    if ka and ko and not (teams(kalshi) or teams(other)) and comparator_kinds(kalshi) != comparator_kinds(other):
        why.append("comparators differ (above/at least/exactly) on a numeric contract")
    if _unknown_side(other):
        why.append("other venue is a two-outcome moneyline with no side named: the Yes token can't be identified")
    if not (kalshi.get("rules") or kalshi.get("full_rules")) or not (other.get("rules") or other.get("full_rules")):
        why.append("rules text missing on one side")
    return {"tier": "not_strict" if why else "strict", "reasons": why}


def classify(row: dict, kalshi: dict, other: dict, differences: list[dict]) -> dict:
    """Tier of a pair: tradeable | review | candidate | rejected. Pure: no DB, no network.

    tradeable = human-confirmed AND every strict gate AND both markets open AND neither side's rules changed
    since the confirmation. Confirmed pairs that fail anything fall to review; unconfirmed pairs that pass every
    automatic gate are review (awaiting confirmation); the rest are candidates.
    """
    status = row.get("status") or "candidate"
    if status == "rejected":
        return {"tier": "rejected", "reasons": ["a person rejected this pair"]}
    auto = auto_tier(row, kalshi, other, differences)
    reasons = list(auto["reasons"])
    for name, m in (("kalshi", kalshi), ("other", other)):
        if (m.get("status") or "").lower() not in OPEN_STATUSES:
            reasons.append(f"{name} market is {m.get('status') or 'unknown'}, not open")
    if status != "confirmed":
        if auto["tier"] == "strict" and not reasons:
            return {"tier": "review", "reasons": ["passes every automatic gate; awaiting human confirmation"]}
        return {"tier": "candidate", "reasons": reasons or ["not confirmed"]}
    ck, co = row.get("confirmed_kalshi_hash"), row.get("confirmed_other_hash")
    if not ck or not co:
        reasons.append("re-confirm: no rules snapshot")
    else:
        if kalshi.get("rules_hash") != ck:
            reasons.append("kalshi rules changed since confirmation")
        if other.get("rules_hash") != co:
            reasons.append("other-venue rules changed since confirmation")
    return {"tier": "review", "reasons": reasons} if reasons else {"tier": "tradeable", "reasons": []}
