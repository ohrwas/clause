"""Deterministic resolution-rules analysis: extract facts and flag ambiguity risks.

No LLM, no network: the same text always yields the same flags, so results are
cheap to recompute, diffable, and safe to run over every market on a venue.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
    "|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
)
DATE_RE = re.compile(
    rf"\b(?:{MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{MONTHS})\b\.?(?:,?\s+\d{{4}})?|\b\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\b"
)
TIME_RE = re.compile(
    r"(?<![\w(])\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z)])|\b(?:midnight|noon)\b"
    r"|\b\d{1,2}:\d{2}\b(?!\s*(?:elapsed|remaining|left|minutes?|mins?|seconds?|of\b))",
    re.I,
)
TZ_RE = re.compile(
    r"\b(?:ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|UTC|GMT|BST|CET|CEST|EET|EEST|WET|WEST|MSK|GST|IST|JST|KST|HKT|SGT|PHT|WIB"
    r"|AEST|AEDT|ACST|AWST|NZST|NZDT|SAST|BRT|ART|AST|HST|AKST|AKDT)\b"
    r"|\b(?:Moscow|Beijing|Hong Kong|Tokyo|Singapore|London|Dubai|Local|local|Atlantic) (?:Standard )?[Tt]ime\b"
    r"|\bLos Angeles time\b|\bNew York time\b"
    r"|\b(?:Eastern|Pacific|Central|Mountain)(?: Standard| Daylight)? Time\b|\bUTC\s?[+-]\s?\d+"
)
URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
NUM_RE = re.compile(r"(?<![\w.])\$?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?|(?<![\w.])\$?\d+(?:\.\d+)?%?")
SOURCE_RE = re.compile(
    r"(?:primary )?resolution source(?: for this market)? (?:will be|is)\s+([^.\n]+)"
    r"|(?:according to|as reported by|as published by|based on (?:data|information|figures) from"
    r"|official (?:data|results|figures) (?:from|published by))\s+([^.;\n]+)",
    re.I,
)
DEADLINE_WORDS = re.compile(
    r"\b(?:by|before|prior to|no later than|until|through|between|on or before|ends?|end of)\b", re.I
)
# Only an *active* announce/report/file step ("Company announces that it has sold...", "reports an IPO")
# can make the announcement differ from the event. "is announced as", "publicly released" or "confirmed by the
# Senate" are the event itself, and "has filed an amendment" is venue boilerplate.
ANNOUNCE_RE = re.compile(
    # "announces that it has sold ..." / "Forbes reports that X has become ..." (the event happened earlier than the report)
    r"\b(?:announc|disclos|report|confirm|file)(?:es|s)\s+that\b(?:\s+\S+){0,4}?\s+(?:has|have|had)\b"
    # "must announce a purchase", "shall disclose any sale" (a duty to announce something that happened)
    r"|\b(?:must|shall|required to)\s+(?:publicly\s+|officially\s+)?(?:announce|disclose|report|file)\b",
    re.I,
)
DEADLINE_REF_RE = re.compile(
    r"within (?:this|the) market'?s? (?:timeframe|time frame|window)|by the (?:market'?s? )?(?:end|close|resolution) date"
    r"|before the deadline|by the deadline",
    re.I,
)
SOURCE_SENTENCE_RE = re.compile(
    r"resolution source|official website|published (?:at|on|by)|will be used|according to the official", re.I
)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
# Periods that do not end a sentence: "Dec. 31", "No. 1", "5 p.m. ET", "U.S. Senate".
_ABBREV_RE = re.compile(
    rf"\b((?:{MONTHS}|Nos?)\.)(?=\s*\d)"
    r"|\b((?:[ap]\.m|U\.S|U\.K|e\.g|i\.e)\.)(?=\s+(?:[a-z0-9]|ET\b|EST\b|EDT\b|CT\b|PT\b|UTC\b|GMT\b|[A-Z][a-z]))"
    r"|\b((?:Mr|Mrs|Ms|Dr|St|Inc|Co|Corp|vs)\.)",
    re.I,
)


def split_sentences(text: str) -> list[str]:
    """Split into sentences without breaking after abbreviations such as 'Dec.' or 'p.m.'."""
    protected = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", "\x00"), text or "")
    return [p.replace("\x00", ".").strip() for p in _SENTENCE_RE.split(protected) if p.strip()]

ANALYZER_VERSION = 6  # bump when flag logic changes so stored scores get recomputed
TIMING_CLARIFIED_RE = re.compile(
    r"regardless of when"
    r"|(?:must|need(?:s)? to|has to) be (?:officially )?(?:announced|reported|confirmed|published|disclosed)"
    r"|(?:announced|reported|confirmed|published|disclosed|made public) (?:by|before|no later than|on or before)"
    r"|date (?:of|on which) (?:the )?(?:announcement|report|disclosure)"
    r"|[,(]?\s*or (?:publicly )?announces? (?:that )?(?:they|he|she|it|the \w+) (?:will|plans? to|intends? to)\b"
    r"|(?:even if|regardless of whether) (?:it is |the \w+ is )?(?:announced|reported|disclosed)",
    re.I,
)
CREDIBLE_RE = re.compile(r"consensus of credible reporting|credible report(?:s|ing)|widely reported|major news (?:outlets|sources)", re.I)
# "credible reporting" after a named source is a fallback, not the way the market resolves.
CREDIBLE_FALLBACK_RE = re.compile(
    r"if neither|if (?:no|none|not)\b|if (?:the )?(?:source|data|information)s? (?:is|are) (?:not |un)?available|unavailable|may (?:also )?be used|"
    r"fallback|otherwise|in the (?:event|absence)|as a backup|instead",
    re.I,
)
DISCRETION_RE = re.compile(
    r"sole discretion|at (?:its|the) (?:own )?discretion|reserves the right|as determined by (?:the )?(?:exchange|kalshi|polymarket)", re.I
)
# Discretion that only covers venue housekeeping (fixing a data error, edge-case settlement price) is common
# boilerplate; discretion over who wins is what makes a market risky.
DISCRETION_EDGE_RE = re.compile(
    r"fair (?:price|value)|replac|material error|error in|rounding|postpon|cancel|abandon|delay|suspend|disqualif|data (?:is|are)|reading",
    re.I,
)
# "significant", "substantial" and "effectively" were also dropped on the second audit (earthquake counts, circuit
# breakers, "effectively removed": defined in context). Dropped after two precision audits (0 of 14 sampled hits were real ambiguity each time): "de facto" (a defined
# term in the market title), "generally", "widely", "substantially" (Pyth feed boilerplate on
# 2k markets), "major" (golf majors), "comparable" (a sales metric), "and/or", "any length of time" (a definition),
# "or otherwise", "similar", "equivalent", "primarily", "materially", "approximately", "in spirit" (Spirit Airlines).
# "clearly", "intended", "reasonable(ly)" are left out on purpose: they appear in Polymarket's standard
# boilerplate on nearly every market, so they carry no signal about a specific market.
VAGUE_TERMS = [
    "essentially", "notable", "in its judgment", "deems appropriate", "reasonable judgment",
]
_VAGUE_RE = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in VAGUE_TERMS) + r")\b", re.I)

SEVERITY_WEIGHT = {"high": 30, "medium": 15, "low": 5, "info": 0}
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}

# (code, severity, pattern, message)
_PATTERN_FLAGS = [
    (
        "CLARIFICATION",
        "medium",
        re.compile(
            # A dated or colon-led "Clarification (9/25/25): ..." note; not "Polymarket will issue a Clarification",
            # which is boilerplate describing what the venue may do later.
            r"(?<!a )\bclarification\s*(?:\(\s*\d|:)|\bupdate(?:d)? (?:on )?(?:" + MONTHS + r")\b|\badditional context\b"
            r"|\brules? (?:were|was|have been) (?:updated|amended|clarified)\b",
            re.I,
        ),
        "Rules were amended in-text after launch; check whether the change favors one side.",
    ),
    (
        "FALLBACK_PRICE",
        "info",
        re.compile(r"fair price|50-50|resolve(?:s)? (?:to )?50\b|last fair price", re.I),
        "Edge cases settle at a fallback price instead of Yes/No.",
    ),
]


@dataclass
class Flag:
    code: str
    severity: str
    message: str
    evidence: str = ""


@dataclass
class Analysis:
    score: int
    flags: list[Flag] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    times: list[str] = field(default_factory=list)
    timezones: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    named_sources: list[str] = field(default_factory=list)
    numbers: list[float] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def flag_codes(self) -> list[str]:
        return [f.code for f in self.flags]


def _uniq(items) -> list:
    seen, out = set(), []
    for x in items:
        k = x.lower() if isinstance(x, str) else x
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _snippet(text: str, start: int, end: int, pad: int = 60) -> str:
    s, e = max(0, start - pad), min(len(text), end + pad)
    return ("…" if s else "") + re.sub(r"\s+", " ", text[s:e]).strip() + ("…" if e < len(text) else "")


def extract_numbers(text: str) -> list[float]:
    """Numbers that look like thresholds: dates, times and bare years are removed first."""
    stripped = TIME_RE.sub(" ", DATE_RE.sub(" ", text))
    out = []
    for m in NUM_RE.finditer(stripped):
        raw = m.group(0)
        is_money_or_pct = raw.startswith("$") or raw.endswith("%")
        val = float(raw.strip("$%").replace(",", ""))
        if not is_money_or_pct and raw.isdigit() and len(raw) == 4 and 1900 <= val <= 2100:
            continue  # a year
        out.append(val)
    return _uniq(out)


def _has_deadline(sentence: str) -> bool:
    if DEADLINE_REF_RE.search(sentence):
        return True
    for m in DATE_RE.finditer(sentence):
        if DEADLINE_WORDS.search(sentence[max(0, m.start() - 60) : m.start()]):
            return True
    return False


def _announce_deadline_sentence(text: str) -> tuple[str, re.Match] | None:
    """First sentence that ties an announce/report/confirm step to a deadline (source sentences excluded)."""
    for sentence in split_sentences(text):
        ann = ANNOUNCE_RE.search(sentence)
        if ann and not SOURCE_SENTENCE_RE.search(sentence) and _has_deadline(sentence):
            return sentence, ann
    return None


def analyze(text: str, sources: list[str] | None = None) -> Analysis:
    text = re.sub(r"\s{2,}", lambda m: "\n" if "\n" in m.group(0) else " ", text or "")  # bound regex work on padded text
    sources = sources or []
    flags: list[Flag] = []

    dates = _uniq(m.group(0) for m in DATE_RE.finditer(text))
    times = _uniq(m.group(0) for m in TIME_RE.finditer(text))
    tzs = _uniq(m.group(0) for m in TZ_RE.finditer(text))
    urls = _uniq(u.rstrip(".,;") for u in URL_RE.findall(text))
    named = _uniq(
        (m.group(1) or m.group(2)).strip()
        for m in SOURCE_RE.finditer(text)
        if (m.group(1) or m.group(2))
    )

    for code, sev, pat, msg in _PATTERN_FLAGS:
        m = pat.search(text)
        if m:
            flags.append(Flag(code, sev, msg, _snippet(text, m.start(), m.end())))

    disc = [m for m in DISCRETION_RE.finditer(text)]
    if disc:
        core = [m for m in disc if not DISCRETION_EDGE_RE.search(text[max(0, m.start() - 220) : m.end() + 220])]
        pick = (core or disc)[0]
        flags.append(
            Flag(
                "DISCRETION",
                "high" if core else "low",
                "Outcome can depend on the venue's own judgment rather than a fixed source."
                if core
                else "Venue discretion is reserved for edge cases (data errors, fallback prices), not for the outcome itself.",
                _snippet(text, pick.start(), pick.end()),
            )
        )
    for cm in CREDIBLE_RE.finditer(text):
        before = text[max(0, cm.start() - 160) : cm.start()]
        after = text[cm.end() : cm.end() + 60]
        if not CREDIBLE_FALLBACK_RE.search(before) and not re.match(r"[^.]{0,40}\b(?:may|can|might|also)\b", after):
            flags.append(
                Flag(
                    "CREDIBLE_REPORTING",
                    "low",  # Polymarket's default source wording: worth listing, not worth ranking on
                    "Resolves on 'credible reporting' instead of a single named source; reasonable people can disagree on what counts.",
                    _snippet(text, cm.start(), cm.end()),
                )
            )
            break

    # Occurrence vs announcement timing (the MicroStrategy-May-2026 failure mode).
    hit = _announce_deadline_sentence(text)
    if hit and not TIMING_CLARIFIED_RE.search(text):
        sentence, ann = hit
        flags.append(
            Flag(
                "ANNOUNCE_VS_OCCUR",
                "high",
                "Ties a deadline to an announce/report/confirm step but never says whether the event must "
                "happen by the deadline or merely be announced by it.",
                _snippet(sentence, ann.start(), ann.end(), pad=90),
            )
        )

    if times and not tzs:
        flags.append(
            Flag("NO_TIMEZONE", "medium", "Gives a time of day without a timezone.", ", ".join(times[:3]))
        )

    if not urls and not named and not sources:
        flags.append(Flag("NO_SOURCE", "medium", "No resolution source is named."))

    vague = _uniq(m.group(0).lower() for m in _VAGUE_RE.finditer(text))
    if vague:
        flags.append(
            Flag(
                "VAGUE_TERMS",
                "medium" if len(vague) >= 3 else "low",
                "Uses undefined qualitative terms that a resolver must interpret.",
                ", ".join(vague[:8]),
            )
        )

    # Only the prose form "between A and B": hyphenated bins ("between 56-57°") are bracket series whose
    # endpoints are included by construction.
    m = re.search(r"between\s{1,3}\$?\d[\d,.]{0,20}\s{0,3}%?\s{1,3}and\s{1,3}\$?\d[\d,.]{0,20}(?!\s{0,2}°)", text, re.I)
    if m and not re.search(r"inclusive|exclusive", text, re.I):
        flags.append(
            Flag("RANGE_INCLUSIVITY", "low", "Numeric range without saying if the endpoints count.", _snippet(text, m.start(), m.end()))
        )

    flags.sort(key=lambda f: SEVERITY_ORDER[f.severity])
    score = min(100, sum(SEVERITY_WEIGHT[f.severity] for f in flags))
    return Analysis(
        score=score,
        flags=flags,
        dates=dates,
        times=times,
        timezones=tzs,
        urls=urls,
        named_sources=named,
        numbers=extract_numbers(text),
    )
