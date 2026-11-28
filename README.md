# clause

**Read the fine print on prediction markets.** `clause` is a CLI that:

- parses Kalshi and Polymarket resolution rules
- flags ambiguous wording
- records every rule change
- keeps a registry of matching markets across the two venues, flagging pairs whose rules differ.

It is read-only and free, and needs no API keys: it uses each venue's public market-data endpoints. Snapshots are stored locally in SQLite at `~/.clause/clause.db`. Every command takes `--json`, so agents and scripts can call it directly.

## Install

```bash
uv tool install git+https://github.com/<you>/clause   # or: pipx install .
```

The PyPI package name is `clause-cli` and the command is `clause`.

## 60-second tour

```bash
clause rules poly:xi-jinping-out-before-2027        # facts + ambiguity flags, live (no sync needed)
clause sync                                          # snapshot every open market (~5 min first time, ~1-2 min after)
clause flags --limit 20                              # biggest markets with risky rules
clause flags --flag ANNOUNCE_VS_OCCUR                # MicroStrategy-style timing risk
clause changes --since 24h                           # rules that changed since the last sync
clause diff poly:some-market                         # what changed, sentence by sentence
clause match run --query bitcoin                     # find Kalshi <-> Polymarket pairs
clause match list --differ-only                      # pairs whose rules don't line up
clause diff kalshi:TICKER poly:slug --text           # side-by-side rules comparison
clause watch add poly:some-market && clause watch run --interval 300   # JSONL alert on any rule edit
```

## Commands

| Command | What it does |
|---|---|
| `rules <ref>` | Pulls out dates, times, timezone, sources and thresholds, and adds ambiguity flags and a risk score from 0 to 100. Fetches live if the market isn't in the snapshot. |
| `sync` | Snapshots every open market and records a change whenever a market's rules text moves. Markets that leave the open feed are marked stale and hidden from `search`, `flags` and `match`. |
| `search <text>` | Finds market refs in the local snapshot. |
| `flags` | Scans the snapshot for risky rules. Filter with `--flag`, `--min-score`, `--venue` and `--query`. |
| `diff <ref>` | Shows a market's rules history. Reverts (A → B → A) are kept. |
| `diff <a> <b>` | Compares two markets and lists the rule differences shown below. |
| `changes` | Lists rule changes detected by `sync` and `watch`. |
| `watch add/remove/list/run` | Polls a watchlist and prints one JSON line per event (`rules_changed` or `error`). It keeps going if one market fails. |
| `match run/list/show/confirm/reject/export` | Builds the cross-venue registry and exports it as JSON. Confirm and reject labels survive later runs. |
| `status` | Shows the store path and counts. |

Market refs look like `kalshi:TICKER`, `poly:market-slug`, or a `polymarket.com/event/...` URL. A URL for a multi-market event lists that event's market slugs so you can pick one.

## Ambiguity flags (`rules`, `flags`)

| Code | Severity | Meaning |
|---|---|---|
| `ANNOUNCE_VS_OCCUR` | high | The rules require that something "is announced/reported/disclosed" by a deadline but never say whether the event itself must happen by then. This is the failure behind the MicroStrategy dispute in May 2026. |
| `DISCRETION` | high / low | High: the venue's own judgment decides the outcome. Low: discretion only over edge cases such as a fair price, a data error or a replacement source. |
| `NO_TIMEZONE` | medium | Gives a time of day without a timezone. |
| `NO_SOURCE` | medium | No resolution source is named. |
| `CLARIFICATION` | medium | A dated clarification was added to the rules after launch. |
| `CREDIBLE_REPORTING` | low | Resolves on "consensus of credible reporting" instead of a named source. This is Polymarket's default wording. |
| `RANGE_INCLUSIVITY` | low | Says "between A and B" without saying whether the endpoints count. |
| `VAGUE_TERMS` | low | Relies on judgment language such as "in its judgment" or "deems appropriate". |
| `FALLBACK_PRICE` | info | Edge cases settle at a fair price instead of Yes or No. |

The risk score adds 30 per high flag, 15 per medium and 5 per low, capped at 100. A score of 30 or more means you should read the rules before trading. On a full sync, about 0.1% of markets score that high.

## Cross-venue differences (`diff a b`, `match`)

| Code | Severity | Meaning |
|---|---|---|
| `THRESHOLD_DIFF` | high | The headline numbers differ ($100k vs $105k). |
| `COMPARATOR_DIFF` | high | One contract is above, below or exact where the other isn't ("above 4.3%" vs "4.3%"). |
| `YEAR_DIFF` | high | The titles name different years ("before 2027" vs "before 2030"). |
| `SCOPE_DIFF` | high | Different city, day, chart, office or stage, e.g. NYC vs Philadelphia, or nominee vs VP. |
| `SIDE_DIFF` | high | The opposite team on a spread, or a reversed exact score. |
| `CLOSE_TIME_DIFF` | medium/high | Close times are more than a day apart. |
| `SOURCE_DIFF` | medium/low | The resolution sources share nothing, e.g. Trading Economics vs Statistics Canada. |
| `TIMEZONE_DIFF` | medium | The deadlines are in different timezones. ET, EST and Eastern Time count as the same zone. |
| `ASYMMETRIC_RISK` | medium | Only one side carries a high or medium ambiguity flag. |
| `INCLUSIVITY_DIFF` | low | Strict vs inclusive threshold ("above 0.7%" vs "0.7% or higher"). |

A pair with any high difference is **not** a safe arbitrage pair.

**Match precision.** This was measured on 374 hand-labelled pairs; the labels are in `tests/fixtures/match_labels.jsonl` and checked by `tests/test_match_eval.py`. At the default `--min-score 0.75`, about 96% of candidates are the same contract and recall is about 93%. Precision is lowest, about 81%, in the 0.75–0.80 band. Always check a pair before relying on it: run `match show`, then `match confirm` or `match reject`.

## Errors and exit codes

- **Exit codes:** `0` OK, `1` user, venue or database error, `2` bad command usage, `130` interrupted.
- **Error output:** errors are a single line. In `--json` mode they are `{"error": "..."}` on stdout. Set `CLAUSE_DEBUG=1` to see tracebacks.
- **Interrupted sync:** if `sync` fails partway through a venue, it keeps everything already fetched, marks that venue `"partial": true`, and exits 1.

## Limits

- Rule history starts on your first `sync`. Edits made before that can't be seen, because neither venue publishes rule history.
- A full sync stores about 370k markets and uses about 800 MB of disk. The first sync takes about 5 minutes; later syncs take 1–2 minutes because unchanged markets are cheap to refresh.
- Flags and matching are deterministic heuristics. They point you to rules worth reading, but they don't replace reading them.
- This is not financial advice, and it never trades.
