# clause

**Read the fine print on prediction markets, and know which Kalshi ↔ Polymarket pairs are actually the same bet.**

`clause` is a free, read-only CLI for traders, arb bots and AI agents. It:

- parses resolution rules on **Kalshi, Polymarket and Polymarket US**, and flags ambiguous wording
- catches rule edits within about a minute
- pairs the same contract across venues
- tells you, with a reason, whether two markets are safe to treat as one.

It needs no API keys and no accounts, and it never trades.

## Setup (one step)

```bash
uv tool install git+https://github.com/ohrwas/clause      # or, once published: uv tool install clause-cli
```

**Connect your AI agent** (one more step):

```bash
clause connect claude    # Claude Code
clause connect codex     # OpenAI Codex
clause connect cursor    # Cursor
```

**Other agents:** any agent that speaks MCP can use the stdio command `clause mcp`.

**What `connect` changes:** run `clause connect <agent> --print` to see the changes first. Existing config files are backed up, and running it twice is safe. Codex and Cursor ask you once to approve the new server.

**Nothing else to set up:**
- While your agent is connected, clause keeps its market data fresh in the background (a re-sync every 5 minutes), so you never need to run `clause sync` yourself.
  - Set `CLAUSE_SYNC_INTERVAL=<seconds>` to change the interval. The minimum is 60 seconds.
  - Set `CLAUSE_AUTOSYNC=0` to turn background syncing off.
- `check` and `rules` work immediately, even before the first sync finishes.

## Quickstart (CLI)

```bash
clause check kalshi:KXNBAGAME-26DEC01MEMPHI-MEM polyus:aec-nba-mem-phi-2026-12-01.mem   # works with no setup
clause sync                         # snapshot every open market (~5 min first time, then ~45 s)
clause pairs --tier strict          # strong automatic matches, best first
clause match show <id>              # both rules side by side + a confirm token
clause match confirm <id> --by alice --expect <token>   # vouch for exactly what you read -> tradeable
clause pairs                        # tradeable pairs, with both prices and the gap (snapshot quotes: see below)
clause status                       # what's stored, how fresh it is, whether background sync runs
```

More:

```bash
clause rules polyus:aec-nba-orl-was-2026-11-28.orl   # one market's facts + ambiguity flags (no sync needed)
clause flags --limit 20                              # biggest markets with risky rules
clause match run --against polyus                    # (re)build the Kalshi <-> Polymarket US registry
clause match export --status confirmed --out team.json   # share your confirmations
clause match import team.json                        # ...or a URL: import someone else's
clause sync --loop                                   # stay current: re-sync every ~60 s, JSONL events on stdout
clause watch run --pairs                             # poll the markets in confirmed pairs every 60 s
```

**Market refs:**
- Kalshi: `kalshi:TICKER`
- Polymarket: `poly:slug`
- Polymarket US: `polyus:slug`, or `polyus:slug.side` for one side of a two-sided market (moneyline, spread, total), e.g. `polyus:aec-nba-mem-phi-2026-12-01.mem`
- Polymarket and Polymarket US URLs work too.

## `check`: is it the same bet?

`clause check A B` fetches both markets live, so it needs no sync and is never stale, and compares their rules.

- **SAFE (exit 0):** only for a `tradeable` pair, meaning a person confirmed it and neither side's rules have changed since.
- **NOT SAFE (exit 1):** comes with reasons. The first reason is the most concrete one, e.g. `SIDE_DIFF: different teams`. A strong automatic match that nobody has confirmed yet says so and comes with its match id, so confirming it is one command.
- **Could not check (exit 2):** a bad ref or a network problem. If a venue is unreachable, `check` uses the local snapshot instead and says so; snapshot data older than 10 minutes is never SAFE.

## Getting tradeable pairs on day one

Pick one:

1. **Confirm them yourself.** Run `clause pairs --tier strict`, then `match show` and `match confirm`.
2. **Import a teammate's or the community's confirmations** with `clause match import <file-or-url>`. A pair is accepted only if both markets' rules today are byte-for-byte what the confirmer saw and show no material difference. Anything else is skipped with the reason.
3. **Opt in to trusting strict matches** with `CLAUSE_TRUST_STRICT=1`, for bots that accept the measured risk. Strict pairs then count as tradeable and SAFE, with a note that no person confirmed them. Strict was 491/491 correct on labelled pairs (95% lower bound 99.2%). That is low risk, not zero risk, so this is off by default.

## For bots

**Tiers** (`clause pairs --tier ...`):

| Tier | Meaning |
|---|---|
| `tradeable` | **Confirmed** by someone you trust (or imported, or trusted strict). Passes every strict gate, both markets are open, the data is fresh, and **neither side's rules have changed since confirmation**. A rule edit drops the pair out of this tier automatically. |
| `strict` | Passes every automatic gate but nobody has confirmed it yet. These are the ones to confirm first. |
| `review` | Needs a human: unconfirmed, confirmed but changed, stale, or missing its snapshot. |
| `candidate` | Looks similar, but a gate fails. Don't trade it. |

**Strict gates:**
- a match score of at least 0.80
- no high or medium rule difference
- no strict-vs-inclusive threshold mismatch
- the same comparator kind on numeric contracts
- rules text on both sides
- an identifiable side

**How games are matched:** head-to-head games (NBA, NFL, NHL, college basketball and football, AHL, CS2, Dota 2) are matched by structure rather than wording. They must be in the same league, on the same local date and between the same two teams, matched by team code or by school/city name. Then the contract must pay on the same team. "Oregon" never matches "Oregon State", and "Pittsburgh wins" pairs only with the Penguins side.

> ⚠️ **Prices are not live.** `pairs` shows each side's last trade (or bid/ask mid) from the last sync, and the `gap` is computed from those. It ignores fees and size. Every `pairs` response carries this warning in `price_notice`. **Check each venue's live order book before trading.** clause tells you *whether* two markets are the same bet. It is not a price feed.

**Honest precision:** across *all* text-matched candidates at the default 0.75 threshold, precision on never-before-seen samples is about 94–97%. That's why only `tradeable` is SAFE.

**Output contract:**
- Every `--json` output is an object with `"schema_version": 1`.
- Lists are `{"schema_version":1,"items":[...]}` and errors are `{"schema_version":1,"error":"..."}`.
- The full schema is in [`src/clause/schema.json`](src/clause/schema.json).

**Exit codes:**
- `check`: 0 SAFE, 1 NOT SAFE, 2 couldn't check.
- Everything else: 0 OK, 1 error, 2 bad usage, 130 interrupted.

**Python:**

```python
from clause import Clause
c = Clause()                       # same DB as the CLI (~/.clause/clause.db, or CLAUSE_DB)
r = c.check("kalshi:KXNBAGAME-26DEC01MEMPHI-MEM", "polyus:aec-nba-mem-phi-2026-12-01.mem")
r["verdict"], r["reasons"], r["match_id"]
for p in c.pairs()["items"]:       # tradeable pairs
    print(p["kalshi"]["ref"], p["other"]["ref"], p["gap"])
c.import_confirmations("https://example.com/team.json")
for event in c.watch(["kalshi:TICKER"], interval=60):   # rules_changed / pair_demoted / error / heartbeat
    ...
```

**MCP tools** (via `clause mcp`):

| Tool | What it does |
|---|---|
| `check` | Is A the same bet as B? Live by default. |
| `rules` | Facts and ambiguity flags for one market. |
| `pairs` | Pairs by tier, with prices and the gap. |
| `search` | Find market refs. |
| `changes` | Recent rule changes. |
| `sync` | How fresh the data is; starts background syncing if it isn't running. |

**Live events** come from `sync --loop` and `watch run`, one JSON object per line. Each has `schema_version`, `event` and `at`:

| Event | Key fields |
|---|---|
| `rules_changed` | ref, title, url, sentence diff, flags |
| `pair_demoted` | match_id, side, reason |
| `market_closed` | |
| `error` | |
| `heartbeat` | |
| `cycle_done` | |

**Detection latency (measured):** a full re-sync of all three venues takes about 35–45 s.
- **Bots** that run `clause sync --loop` (every 60 s) see a rule edit on any open market within about a minute.
- **Agents** using background sync (every 5 minutes) see it within about 6 minutes.
- **Pairs you confirmed** are re-checked every 60 s by `clause watch run --pairs`.

## Ambiguity flags (`rules`, `flags`)

| Code | Severity | Meaning |
|---|---|---|
| `ANNOUNCE_VS_OCCUR` | high | Requires something to be "announced" by a deadline without saying whether the event itself must happen by then. This is the failure behind the MicroStrategy dispute. |
| `DISCRETION` | high / low | High: the venue's judgment decides the outcome. Low: discretion over edge cases only. |
| `NO_TIMEZONE` | medium | A time of day without a timezone. |
| `NO_SOURCE` | medium | No resolution source named. |
| `CLARIFICATION` | medium | A dated clarification was added after launch. |
| `CREDIBLE_REPORTING` | low | "Consensus of credible reporting" instead of a named source. |
| `RANGE_INCLUSIVITY` | low | "Between A and B" without saying whether the endpoints count. |
| `VAGUE_TERMS` | low | Judgment language such as "in its judgment". |
| `FALLBACK_PRICE` | info | Edge cases settle at a fair price. |

## Cross-venue differences (`check`, `diff a b`, `match`)

| Code | Severity | Meaning |
|---|---|---|
| `THRESHOLD_DIFF` | high | Different headline numbers. |
| `COMPARATOR_DIFF` | high | Above, below or exact on one side but not the other. |
| `YEAR_DIFF` | high | Different years. |
| `SCOPE_DIFF` | high | Different city, day, office, stat or contract type. |
| `SIDE_DIFF` | high | The opposite team, or a reversed score. |
| `CLOSE_TIME_DIFF` | high / low | High only above 30 days. Venues stamp "close" days after the event. |
| `SOURCE_DIFF` | medium / low | Different resolution sources. |
| `TIMEZONE_DIFF` | medium | Different timezones (ET, EST and Eastern count as the same). |
| `ASYMMETRIC_RISK` | medium | Only one side carries a high or medium ambiguity flag. |
| `INCLUSIVITY_DIFF` | low | "Above 0.7%" vs "0.7% or higher". |

## Limits

- **Rule history starts on your first sync.** Neither venue publishes past rule versions.
- **Polymarket US game coverage depends on Kalshi listing the game.** Polymarket US lists far more college games and tennis than Kalshi. Every game both venues list in the supported leagues gets paired. Soccer three-way moneylines, tennis and table tennis aren't matched structurally yet.
- **International Polymarket two-outcome moneylines never reach `strict`,** because clause can't tell which token is "Yes".
- **Disk and sync time:** a full snapshot is about 450k markets and about 1 GB of disk. The first sync takes about 5 minutes. Markets that closed more than 30 days ago are pruned automatically once a day (or run `clause prune`), so the database doesn't keep growing.
- **Tested on macOS.**
- **Not financial advice.** clause never trades.
