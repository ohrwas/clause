---
name: clause
description: Read, risk-check, diff and cross-match prediction-market resolution rules (Kalshi, Polymarket, Polymarket US) with the `clause` CLI or its MCP tools. Use it when the user asks:
  - whether a market's rules are ambiguous
  - whether a Kalshi market and a Polymarket market are really the same bet
  - which cross-venue pairs are safe to trade
  - what changed in a market's rules
  - to monitor markets for rule edits
---

# clause: prediction-market rules tooling

If the `clause` MCP tools are connected (`rules`, `check`, `pairs`, `search`, `changes`), use them. Otherwise run the CLI with `--json` and parse the output: every object has `schema_version`, lists come back as `items`, and errors come back as `error`.

Market refs:
- `kalshi:TICKER`
- `poly:slug`
- `polyus:slug`, or `polyus:slug.side` for one side of a Polymarket US moneyline, spread or total
- a Polymarket URL

## Pick the command

| Question | Command |
|---|---|
| "Is Kalshi X the same bet as Polymarket Y?" | `clause check kalshi:X polyus:Y --json`. SAFE (exit 0) only for a confirmed pair. If the reason is "unconfirmed", the auto-match is strong but needs the user to review and confirm it. |
| "Which pairs can I trade?" | `clause pairs --json` (tradeable tier). Use `--tier strict` for good unconfirmed candidates. |
| "Are this market's rules ambiguous?" | `clause rules <ref> --json` (works with no sync) |
| "Which big markets have risky rules?" | `clause flags --min-score 30 --json` |
| "Did the rules change?" | `clause changes --since 24h --json`, then `clause diff <ref> --json` |
| "Find a market's ref" | `clause search "<words>" --json` |
| "No data yet" error or empty results | Run `clause sync` once (about 5 minutes) and tell the user it's a one-time step. |

## Reading results

- **`check` / `pairs`:** only `tradeable` pairs (confirmed, no material difference, rules unchanged since confirmation) are safe to act on automatically. For anything else, show the user the `reasons`.
- **`analysis.flags[]` (from `rules`):** each flag has a code, severity, message and evidence. Quote the evidence.
- **`analysis.score` (from `rules`):** a score of 30 or more means "read the rules carefully before trading".
- **Differences:** any high one (`THRESHOLD_DIFF`, `COMPARATOR_DIFF`, `YEAR_DIFF`, `SCOPE_DIFF`, `SIDE_DIFF`, or `CLOSE_TIME_DIFF` over 30 days) means the two markets are not the same bet.
- **Heuristics:** flags and matching are heuristics. Before claiming how a market will resolve, read its `rules` text yourself.

## Don'ts

- Don't run `clause sync` more than once per session. A re-sync takes about 45s, the first one about 5 minutes.
- Don't run `clause match confirm` on the user's behalf without showing them both rules and getting a yes. A confirmation is what makes a pair tradeable for bots.
