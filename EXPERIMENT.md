# Experiment log — BBL|16 Predictor

## Status

**PRE-SEASON** — implementation scaffolded; season opens 12 December 2026.

## Integrity decisions

- **Lookahead:** 12 hours before `first_ball_utc` (morning-of for typical evening games).
- **Scored version:** latest prediction version with `made_at` strictly before `first_ball_utc`.
- **No backfill:** missed pre-first-ball windows become `missed` and stay blank on the agent column.
- **Player ties:** exact-hit counts as **0.5** if the pick is one of the tied players.
- **Most economical eligibility:** bowled at least **2.0** overs (stored on every prediction version).
- **Candidate sets:** player markets score only against the frozen candidate list on the scored version.
- **Result lock:** provisional until two agreeing lookups **or** 24h after first ball.
- **Finals:** fixtures exist as placeholders; predict only once both teams are named in `data/fixtures.json`.

## Dependency pins

- `google-genai==2.34.0`
- Default model: `gemini-2.5-flash` (override with repo variable `GEMINI_MODEL`)

## Incidents

_None yet._

## Missed markets

_None yet._

## Final verdict

_Pending season end._
