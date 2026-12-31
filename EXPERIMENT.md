# Experiment log — BBL|16 Predictor

## Status

**IN SEASON** — BBL|16 underway from 12 December 2026.

## Integrity decisions

- **Lookahead:** 12 hours before `first_ball_utc` (morning-of for typical evening games).
- **Scored version:** latest prediction version with `made_at` strictly before `first_ball_utc`.
- **No backfill:** missed pre-first-ball windows become `missed` and stay blank on the agent column.
- **Player ties:** exact-hit counts as **0.5** if the pick is one of the tied players.
- **Most economical eligibility:** bowled at least **2.0** overs (stored on every prediction version).
- **Candidate sets:** player markets score only against the frozen candidate list on the scored version.
- **Result lock:** provisional until two agreeing lookups **or** 24h after first ball.
- **Finals:** placeholders auto-fill from official announcements during scheduled runs (lead window: 5 days before the nearest TBA final). Fill-blanks only — named teams/venues are never overwritten. Predict only once both teams are named.
- **Free-tier tooling (2026-12-13):** Gemini **Google Search grounding is not used**. Free-tier Search for Gemini 3.x is effectively unavailable (systematic 429s); 2.5 Search also 429’d on opening night. **Predict path:** scrape public ESPN squads / news / preview articles + Open-Meteo weather (`src/research_context.py`), inject into the Gemini prompt, store a research audit on each prediction version. **Results path:** ESPN scoreboard/scorecard scrape (`src/espn_results.py`).
- **Official XI lock (2026-12-16, widened 2027-01-01):** From **T−40 minutes** to first ball, poll cricket.com.au match-centre scorecard (`apiv2 …/views/scorecard`) for the Teams-tab XI (toss ~T−30). When both XIs are published, append an `xi_locked` prediction version whose batting and bowling pools are the full playing XI (designated fielders excluded). ESPN roster starters are a fallback if CA is still TBA. If first ball is within 150 minutes and no `xi_locked` version exists, the predict job holds and polls until the XI is locked or first ball. Dense cron runs every 15 minutes from 04:00–11:45 UTC.
- **Player pools (2027-01-01):** Top-runs and most-economical pools are every available squad/XI player. Role filters are not applied (part-timers can win economy at the 2.0-over minimum; bowlers can top-score). Unavailable names and designated fielders stay banned.
- **Season form (2027-01-01):** Predict research includes aggregated BBL|16 batting/bowling figures from completed ESPN roster scorecards, cached under `data/cache/season_form/` (gitignored). Prompt tells the model to prefer this season’s form over reputation.
- **Candidate lists (2027-01-01):** Prompt asks for 6–10 candidates from both teams. If a card comes back thinner, the runner retries Gemini once, then still stores a valid 2+ name card rather than failing the job. Scoring rules are unchanged: exact hit vs the frozen list; min overs remains 2.0. Job timeout is 240 minutes so the XI hold can finish.

## Dependency pins

- `google-genai==2.34.0`
- Default model: `gemini-3.8-flash` (override with repo variable `GEMINI_MODEL`)

## Incidents

- **2026-12-12** — Opening match (`melbourne-renegades` vs `perth-scorchers`) entered the 12h window; scheduled predict failed with Gemini `429 RESOURCE_EXHAUSTED` on `gemini-2.5-flash` + Google Search. Watchdog correctly alerted (no pre-first-ball winner card). Interim mitigation: default model moved to `gemini-3.8-flash`, retries + no-search fallback, extra 19:00 AEDT cron. Match 1 card was written without Search.
- **2026-12-13** — Result lookups via Gemini Search kept 429’ing; no-search fallback falsely treated Dec 2026 as “future” → `unavailable`. Manual ESPN lock recorded Scorchers win. Durable free-tier fix: disable Gemini Search entirely; results via ESPN scrape.
- **2026-12-13 (later)** — Model-only predict (no scraped evidence) rejected as near coin-flip. Replaced with scrape-then-prompt research context (ESPN + Open-Meteo) before Gemini.
- **2026-12-15** — Heat vs Sixers scored version picked **Matthew Kuhnemann** for most economical; he did not play (Test call-up). Root cause: later research refresh dropped the match preview and kept him in the full squad list with no unavailable filter. Mitigation: derive unavailable players from preview text, expose eligible batting/bowling pools in the prompt, reject cards that pick unavailable / out-of-pool players.
- **2026-12-15/16** — Heat result first ESPN write failed (`No eligible bowling figures` — scorecard HTML not yet parseable); later scrape succeeds. Morning predict `2026-12-16` Thunder/Strikers failed hard on Gemini `503 UNAVAILABLE` (high demand) because retries only covered quota/429. Mitigation: retry 503/high-demand/transient errors.
- **2026-12-16** — Player-market miss on Heat/Sixers (Kuhnemann) plus research that bigbash.com.au match pages app-redirect and ESPN starters appear only post-match. Solution: cricket.com.au Teams XI via scorecard API at T−20m → `xi_locked` final pre-first-ball version.
- **2027-01-01** — After 18 scored matches, winner hit rate was 61.1% (Brier 0.247) while top-runs / most-economical exact hits were 16.7% / 13.9%. Coverage ceiling was the main leak: the actual top scorer was in the candidate list in 8/18 matches, economy in 7/18. Role-filtered pools, 4–5 name lists, missing XI locks after delayed evening crons, and no this-season form. Mid-season change (does **not** rewrite historical cards or scoring): T−40m XI window + hold/poll, full-XI/squad pools, ESPN season form in the prompt, wider candidate lists. Min overs stays 2.0.

## Missed markets

_None yet._

## Final verdict

_Pending season end._
