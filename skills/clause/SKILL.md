---
name: clause
description: >-
  Read, risk-check, diff and cross-match prediction-market resolution rules on Kalshi, Polymarket and Polymarket US,
  using the `clause` MCP tools or CLI. Use it when the user asks:
  - whether a Kalshi market and a Polymarket market are really the same bet
  - which cross-venue pairs are safe to trade
  - whether a market's rules are ambiguous
  - what changed in a market's rules
---

# clause: prediction-market rules tooling

## How to call clause

- **MCP tools** (`check`, `rules`, `pairs`, `search`, `changes`, `sync`): use them if they're connected.
- **CLI:** otherwise run the CLI with `--json`. Every object it returns has `schema_version`, lists come back as `items`, and errors come back as `error`.

Market refs:
- Kalshi: `kalshi:TICKER`
- Polymarket: `poly:slug`
- Polymarket US: `polyus:slug`, or `polyus:slug.side` for one side of a moneyline, spread or total
- a Polymarket URL also works

## Pick the tool

| Question | Use |
|---|---|
| "Is Kalshi X the same bet as Polymarket Y?" | `check` with a and b. It fetches both markets live, so it works with no setup. |
| "Which pairs can I trade?" | `pairs` (tradeable). For good candidates that still need confirming, use tier `strict`. |
| "Are this market's rules ambiguous?" | `rules` (works with no setup) |
| "Did the rules change?" | `changes`, then `rules` for a market |
| "Find a market's ref" | `search` (needs data, see below) |
| "Is the data ready / fresh?" | `sync` reports freshness and starts background syncing if needed. |

## Reading results

- **`check` verdict SAFE:** the pair is confirmed and unchanged since confirmation, so it is safe to act on.
- **`check` verdict NOT_SAFE:** read `reasons` and report the first one, which is the most concrete.
  - If the reason says "unconfirmed: strong automatic match", the markets very likely are the same bet, but a person must confirm it. Tell the user, and give them the `match_id` and the `clause match show <id>` / `clause match confirm <id> --by NAME` commands.
  - Never confirm on the user's behalf without showing them both rules and getting a yes.
- **`pairs` prices and gap:** these are snapshot quotes, not live order books. Always tell the user to check live bid/ask (and fees) before trading. Never present a gap as a guaranteed profit.
- **`notes`:** mention them. For example, "used the local snapshot", or "trusted strict automatic match (CLAUSE_TRUST_STRICT=1): not confirmed by a person".
- **Empty `search`/`pairs`/`changes` with a `note` about the first sync:** the data is still loading, which takes about 5 minutes the first time. Say so. `check` and `rules` work meanwhile.
- **Any high difference** (`THRESHOLD_DIFF`, `COMPARATOR_DIFF`, `YEAR_DIFF`, `SCOPE_DIFF`, `SIDE_DIFF`) means it's not the same bet.
- **Flags and matching are heuristics.** Before claiming how a market will resolve, quote its `rules` text.

## Don'ts

- Don't call `clause sync` from the CLI when the MCP server is running. It already keeps the data fresh.
- Don't present NOT_SAFE "unconfirmed" as "different markets". It means "probably the same, needs a person to confirm".
