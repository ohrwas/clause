# clause

**Read the fine print on prediction markets, and know which Kalshi ↔ Polymarket pairs are actually the same bet.**

`clause` is a free, read-only CLI for traders, arb bots and AI agents. It:

- parses resolution rules on **Kalshi, Polymarket and Polymarket US**
- flags ambiguous wording
- catches rule edits within about a minute
- keeps a registry of cross-venue pairs, with a **tradeable** tier that bots can act on.

It needs no API keys or accounts and doesn't trade.

## Setup (one step)

```bash
uv tool install clause-cli        # or: pipx install clause-cli
```

**Connect your AI agent** (one more step, optional):

```bash
clause connect claude    # Claude Code
clause connect codex     # OpenAI Codex
clause connect cursor    # Cursor
```

Any other agent that speaks MCP: point it at the stdio command `clause mcp`. Use `clause connect <agent> --print` to see what would change before anything is written. Existing config files are backed up first, and running it twice is safe.

## Quickstart

```bash
clause sync                                       # 1. snapshot every open market (~5 min first time, then ~45 s)
clause pairs                                      # 2. pairs that are safe to trade across venues
clause check kalshi:TICKER polyus:slug.side       # 3. SAFE (exit 0) only for a confirmed, tradeable pair; else NOT SAFE (exit 1) + reasons
```

More:

```bash
clause rules polyus:aec-nba-orl-was-2026-11-28.orl   # one market's facts + ambiguity flags (works with no sync)
clause flags --limit 20                              # biggest markets with risky rules
clause match run --against polyus                    # find Kalshi <-> Polymarket US pairs
clause match show <match_id>                         # both rules side by side + a confirm token
clause match confirm <match_id> --by alice --expect <token>   # vouch for exactly what you read -> tradeable
clause sync --loop                                   # stay current: re-sync every ~60 s, JSONL events on stdout
clause watch run --pairs                             # poll the markets in confirmed pairs every 60 s
```

Market refs look like `kalshi:TICKER`, `poly:slug`, `polyus:slug` or `polyus:slug.side`. Polymarket and Polymarket US URLs work too. Polymarket US two-sided markets (moneylines, spreads, totals) get one ref per side, e.g. `polyus:aec-nba-orl-was-2026-11-28.orl`.

## For bots

**Tiers** (`clause pairs --tier ...`):

| Tier | Meaning |
|---|---|
| `tradeable` | **Confirmed by a person or agent you trust**, passes every strict gate, both markets are open, and **neither side's rules have changed since confirmation**. A rule edit on either side drops the pair out of this tier automatically. |
| `strict` | Passes every automatic gate but is not yet confirmed. Measured precision is 491/491 on labelled data (95% lower bound 99.2%). These are the pairs worth confirming first. |
| `review` | Needs a human: unconfirmed, or confirmed but its rules changed or its snapshot is missing. |
| `candidate` | Looks similar, but at least one gate fails. Do not trade it. |

**Strict gates:**
- match score is at least 0.80
- no high or medium rule difference
- no strict-vs-inclusive threshold mismatch
- the same comparator kind on numeric contracts
- rules text on both sides
- the side is identifiable

**`check` SAFE means exactly one thing:** the pair is `tradeable`. Strict but unconfirmed pairs return NOT SAFE, with the reason "unconfirmed".

**Confirming safely:**
- `match confirm` refuses when the current rules carry any high or medium difference.
- With `--expect <token>` (the token comes from `match show`), it also refuses if either side's rules changed after you read them.
- Pairs older than 5 minutes without a sync drop to `review`. Keep `clause sync --loop` running, or use `check --live`.

**Honest precision:** across *all* candidates at the default 0.75 threshold, precision measured on never-before-seen samples is about 94–97%. Each fresh sample turns up a few new kinds of mismatch. **That is why bots should trade only `tradeable` pairs**: automatic gates plus a confirmation, re-checked on every rule change.

**Output contract:**
- Every `--json` output is an object with `"schema_version": 1`.
- Lists come as `{"schema_version":1,"items":[...]}` and errors as `{"schema_version":1,"error":"..."}`.
- The schema is in [`src/clause/schema.json`](src/clause/schema.json).
- `schema_version` only changes on breaking changes.

**Exit codes:**
- `check`: 0 SAFE, 1 NOT SAFE, 2 couldn't check.
- Everything else: 0 OK, 1 error, 2 bad usage, 130 interrupted.

**Python:**

```python
from clause import Clause, ClauseError
c = Clause()                                   # same DB as the CLI (~/.clause/clause.db, or CLAUSE_DB)
c.check("kalshi:KXNBAGAME-26NOV28ORLWAS-ORL", "polyus:aec-nba-orl-was-2026-11-28.orl")["verdict"]  # "SAFE" once confirmed
for p in c.pairs(tier="tradeable")["items"]:
    print(p["kalshi"]["ref"], p["other"]["ref"], p["gap"])
for event in c.watch(["kalshi:TICKER"], interval=60):   # rules_changed / pair_demoted / error / heartbeat
    ...
```

Methods: `rules`, `compare`, `check`, `pairs`, `search`, `changes`, `sync`, `watch`. They return the same dicts as `--json`.

**Live events** come from `sync --loop` and `watch run`, one JSON object per line. Each has `schema_version`, `event` and `at`:

| Event | Key fields |
|---|---|
| `rules_changed` | ref, title, url, sentence diff, flags |
| `pair_demoted` | match_id, side, reason |
| `market_closed` | |
| `error` | |
| `heartbeat` | |
| `cycle_done` | per-venue timings |

**Detection latency (measured):**
- A full re-sync of all three venues takes about 45 s, so a rule edit on any open market surfaces within about a minute.
- Markets in confirmed pairs are re-checked every 60 s by `watch run --pairs`.

## Ambiguity flags (`rules`, `flags`)

| Code | Severity | Meaning |
|---|---|---|
| `ANNOUNCE_VS_OCCUR` | high | Requires that something "is announced/reported" by a deadline, but never says whether the event itself must happen by then. This is the failure behind the MicroStrategy dispute. |
| `DISCRETION` | high / low | High: the venue's own judgment decides the outcome. Low: discretion only over edge cases. |
| `NO_TIMEZONE` | medium | A time of day without a timezone. |
| `NO_SOURCE` | medium | No resolution source named. |
| `CLARIFICATION` | medium | A dated clarification was added after launch. |
| `CREDIBLE_REPORTING` | low | Resolves on "consensus of credible reporting" (Polymarket's default wording). |
| `RANGE_INCLUSIVITY` | low | "Between A and B" without saying whether the endpoints count. |
| `VAGUE_TERMS` | low | Judgment language such as "in its judgment". |
| `FALLBACK_PRICE` | info | Edge cases settle at a fair price instead of Yes or No. |

The risk score adds 30 per high flag, 15 per medium flag and 5 per low flag, capped at 100. A score of 30 or more means: read the rules before trading.

## Cross-venue differences (`check`, `diff a b`, `match`)

| Code | Severity | Meaning |
|---|---|---|
| `THRESHOLD_DIFF` | high | Different headline numbers. |
| `COMPARATOR_DIFF` | high | Above, below or exact on one side but not the other. |
| `YEAR_DIFF` | high | Different years. |
| `SCOPE_DIFF` | high | Different city, day, office, stat or contract type. |
| `SIDE_DIFF` | high | The opposite team, or a reversed score. |
| `CLOSE_TIME_DIFF` | high / low | High above 30 days. Smaller gaps are normal, because venues stamp close days after the event. |
| `SOURCE_DIFF` | medium / low | Different resolution sources. |
| `TIMEZONE_DIFF` | medium | Different timezones (ET, EST and Eastern count as the same). |
| `ASYMMETRIC_RISK` | medium | Only one side carries a high or medium ambiguity flag. |
| `INCLUSIVITY_DIFF` | low | "Above 0.7%" vs "0.7% or higher". |

## Limits

- **Rule history starts on your first `sync`.** Neither venue publishes past rule versions.
- **Polymarket US coverage:** pairs are found only for games where both venues use the same team codes. That's about 1 in 10 Polymarket US games today. Futures and props match through their text.
- **International Polymarket two-outcome moneylines never reach `strict`,** because clause can't tell which token is "Yes".
- **Disk and sync time:** a full snapshot holds about 450k markets and takes about 1 GB of disk. The first sync takes about 5 minutes.
- **Flags and matching are deterministic heuristics:** they point you to what to read and don't replace reading it.
- **Not financial advice.** clause never trades.
