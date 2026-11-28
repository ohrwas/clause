"""Cross-venue market matching: candidate pairs via TF-IDF over titles, gated by dates and thresholds."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable

from .diff import _parse_dt, comparator_kinds, comparators, facet_conflicts, headline_numbers, headline_years, side_conflict, teams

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


def doc_text(m: dict) -> str:
    return " ".join(x for x in (m.get("event_title"), m.get("title"), m.get("outcome")) if x)


def match_id(kalshi_ref: str, poly_ref: str) -> str:
    return "m_" + hashlib.sha1(f"{kalshi_ref}|{poly_ref}".encode()).hexdigest()[:16]


def _vector(tokens: list[str], idf: dict[str, float]) -> tuple[dict[str, float], float]:
    tf = Counter(tokens)
    vec = {t: (1 + math.log(c)) * idf.get(t, 0.0) for t, c in tf.items()}
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return vec, norm


def _date_factor(a: dict, b: dict) -> float:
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
    """Return candidate pairs [{kalshi, poly, score, text_sim}] sorted by score desc."""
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
    out.sort(key=lambda d: -d["score"])
    return out
