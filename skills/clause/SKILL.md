---
name: clause
description: Read, risk-check, diff and cross-match prediction-market resolution rules (Kalshi, Polymarket) with the `clause` CLI. Use when asked whether a market's rules are ambiguous, what changed in a market's rules, whether a Kalshi and a Polymarket market are really the same bet, or to monitor markets for rule edits.
---

# clause: prediction-market rules tooling

Always pass `--json` and parse the output. Market refs are `kalshi:TICKER`, `poly:market-slug`, or a Polymarket URL.

## Pick the command

| Question | Command |
|---|---|
| "Are this market's rules ambiguous?" | `clause rules <ref> --json` (works with no sync) |
| "Which big markets have risky rules?" | `clause sync --json`, then `clause flags --min-score 30 --json` |
| "Did the rules change?" | `clause diff <ref> --json` or `clause changes --since 24h --json` |
| "Is Kalshi X the same bet as Polymarket Y?" | `clause diff kalshi:X poly:Y --text --json` |
| "Find cross-venue pairs" | `clause match run --query <topic> --json`, then `clause match list --differ-only --json` |
| "Find a market's ref" | `clause search "<words>" --json` (needs a prior sync) |
| "Alert me on rule edits" | `clause watch add <ref>`, then `clause watch run --once` (prints JSONL; good for cron) |

## Reading results

- `analysis.flags[]`: each flag has a `code`, a `severity` (high, medium, low or info), a `message`, and `evidence`, which quotes the text that triggered it. Quote the evidence to the user.
- `analysis.score`: 0–100. Treat 30 or more as "read the rules carefully before trading".
- `differences[]` in a two-market diff: `THRESHOLD_DIFF`, `COMPARATOR_DIFF`, `YEAR_DIFF`, `SCOPE_DIFF`, `SIDE_DIFF`, `CLOSE_TIME_DIFF`, `SOURCE_DIFF`, `TIMEZONE_DIFF`, `ASYMMETRIC_RISK` and `INCLUSIVITY_DIFF`. If any is high, the pair is **not** a safe arbitrage pair.
- Errors: exit code 1 with `{"error": "..."}` on stdout. Report the message; don't retry in a loop.
- Match candidates at the default 0.75 are about 96% precise. Below 0.80 precision drops to about 81%, so check those pairs before relying on them.
- Flags are heuristics. Before saying a market will resolve a certain way, read the `rules` text yourself.

## Don'ts

- Don't run `clause sync` repeatedly in one session. It takes minutes and pulls about 200k markets.
- Don't `match confirm` a pair until you've checked that both resolution criteria really describe the same event.
