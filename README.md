# BBL Predictor

An experiment to see how accurately an AI agent can forecast the **Men's Big Bash League** (season starting **12 December 2026**).

No money is involved. The point is to measure, honestly, how well the agent does against simple baselines — with an audit trail that proves every forecast was locked **before the first ball**.

This design incorporates the failure mode from the RLWC 2026 run: an unpinned `google-genai` major upgrade silently broke every Gemini call while GitHub Actions stayed green. That must not happen here.

## Markets

Three separate markets per match. Do not fold them into one score.

| Market | What is forecast | Primary score |
|---|---|---|
| **Match winner** | Home / away win probability + predicted margin (runs) | Hit rate, Brier, margin error |
| **Top run scorer** | Player most likely to score the most runs in the match | Exact-hit rate (+ optional Brier over the candidate set) |
| **Most economical bowler** | Player most likely to have the lowest economy rate among bowlers who bowl a minimum overs threshold | Exact-hit rate (+ optional Brier over the candidate set) |

Each market has its own summary on the scoreboard and its own baselines. A noisy player market must not drag the match-winner numbers.

## How it works

A GitHub Actions workflow runs on a fixed schedule during the season. Each run does four things:

1. **Discover / load fixtures.** Prefer the curated `data/fixtures.json`. Discovery may fill gaps, but the published schedule is source of truth.
2. **Predict.** For each match with first ball in the next lookahead window, the runner scrapes public ESPN squads/news/previews, this season’s completed ESPN player stats, and Open-Meteo weather, then Gemini forecasts from that research bundle (no paid Gemini Search). From **T−40m** it polls cricket.com.au for the official toss XI. If first ball is within 150 minutes and the scored path is not yet `xi_locked`, the job stays alive and keeps polling until the XI lands or first ball. When both XIs are published, it appends an `xi_locked` final version whose player pools are the full playing XI (designated fielders excluded). It writes forecasts for all three markets when evidence is good enough; otherwise it refuses a market rather than inventing a card.
3. **Record.** Predictions are append-only JSON under `data/predictions/`. Commit history is the audit trail.
4. **Score.** Finished matches get results from ESPN public scorecards under `data/results/`. The scoreboard (`SCOREBOARD.md`, `docs/index.html`) updates from disk.

The scored forecast for each market is the **latest version made before the first ball**.

## Integrity rules

- Forecasts only before the first ball. Hard cutoff: once first-ball time has passed, that match is never predicted.
- No backfill. If a pre-first-ball window is missed, mark the market `missed` and leave the agent column blank for that match. Do not recreate forecasts with live or post-match search.
- Append-only predictions. Earlier versions are never edited or deleted.
- The agent must refuse if it can see live or final scorecard stats for the match it is forecasting.
- Player markets require a named candidate set stored on the prediction (the XI / likely XI used at forecast time). Do not score a free-text name that was not in that set.
- Most economical bowler: define and store the eligibility rule on every prediction (recommended default: bowled at least **2.0 overs**). Score only among eligible bowlers.
- Do not hand-edit `data/predictions/` once the season starts.

## Failure prevention (required)

These are not optional nice-to-haves. They are the difference between a finished experiment and a green CI lie.

1. **Pin dependencies.** Exact versions in `requirements.txt` (and ideally a lockfile). Example shape: `google-genai==2.34.0`. Never ship `google-genai>=…` on the critical path.
2. **Pin the model.** Default model id in code plus an optional repo variable override. Record the model id on every prediction version.
3. **Fail the job on API / schema failure.** Discovery, predict, and result-lookup errors must exit non-zero. Do not catch-and-continue around Gemini.
4. **Progress assertion.** Inside the season window, fail (or page) if fixtures are due inside the lookahead and the run wrote **zero** new prediction versions, or if finished matches remain unscored past the lock window with no result write attempted successfully.
5. **Canary.** After any dependency or prompt change, run a manual workflow with a live Gemini call before trusting the schedule.
6. **Watchdog.** A second check (workflow or external alert) that lists:
   - matches with first ball in the next 4 hours and no pre-first-ball prediction for market `winner`
   - finished matches still `pending` / missing results after N hours
7. **Treat green checks as necessary, not sufficient.** A timestamp-only scoreboard commit is a smell, not success.

## Repo layout (intended)

```
.github/workflows/predict.yml   Schedule + fail-loud automation
.github/workflows/watchdog.yml  Stale-forecast / unscored-result alerts
src/run.py                      Predict, record, score
src/espn_results.py             ESPN scorecard scrape (results; free-tier)
src/research_context.py         ESPN + Open-Meteo research bundle for predicts
src/season_form.py              BBL|16 player form from completed ESPN scorecards
src/ca_xi.py                    cricket.com.au official XI (T−40m lock)
requirements.txt                Pinned dependencies
data/fixtures.json              Full season fixtures (curated)
data/predictions/               One file per match, append-only versions
data/results/                   One file per finished match
data/baseline_odds.json         Optional manual market probs (read-only)
SCOREBOARD.md                   Auto-generated tally
docs/index.html                 HTML scoreboard
docs/scoreboard.json            JSON payload for the HTML page
EXPERIMENT.md                   Status, incidents, integrity decisions
README.md                       This file
```

## Prediction file shape

One file per match, e.g. `2026-12-12_men_sydney-sixers_melbourne-stars.json`.

Each version should include at least:

```json
{
  "made_at": "2026-12-12T02:00:00Z",
  "model": "gemini-3.8-flash",
  "sdk": "google-genai==2.34.0",
  "first_ball_utc": "2026-12-12T08:15:00Z",
  "venue": "SCG",
  "conditions_notes": "short pitch / evening dew risk / …",
  "markets": {
    "winner": {
      "home_win_prob": 0.58,
      "away_win_prob": 0.42,
      "predicted_margin": 12,
      "predicted_winner": "home",
      "reasoning": "…"
    },
    "top_runs": {
      "status": "ok",
      "candidates": ["Player A", "Player B", "Player C", "Player D", "Player E", "Player F"],
      "pick": "Player A",
      "probs": {"Player A": 0.22, "Player B": 0.18, "Player C": 0.16, "Player D": 0.16, "Player E": 0.14, "Player F": 0.14},
      "reasoning": "…"
    },
    "most_economical": {
      "status": "ok",
      "min_overs": 2.0,
      "candidates": ["Bowler W", "Bowler X", "Player Y", "Bowler Z", "Allrounder Q", "Batter R"],
      "pick": "Bowler X",
      "probs": {"Bowler W": 0.18, "Bowler X": 0.19, "Player Y": 0.16, "Bowler Z": 0.16, "Allrounder Q": 0.16, "Batter R": 0.15},
      "reasoning": "…"
    }
  }
}
```

Allowed market statuses: `ok`, `refuse` (with `reason`), `missed` (window lost; never backfilled).

Probabilities inside a player market should be normalised over the stored candidate set (they need not sum to 1 across the whole squad if only a shortlist is scored — but then state that clearly and keep the shortlist fixed on the version).

## Results file shape

```json
{
  "match_id": "2026-12-12_men_sydney-sixers_melbourne-stars",
  "home_score": 168,
  "away_score": 155,
  "winner": "home",
  "margin": 13,
  "top_runs": {"player": "Player A", "runs": 72},
  "most_economical": {"player": "Bowler X", "economy": 5.25, "overs": 4.0},
  "locked": true,
  "source": "…"
}
```

Result locking: provisional until two agreeing lookups **or** a fixed time after the first ball (e.g. 24h), then lock. Wrong locks can be corrected by hand in `data/results/`; prediction files stay untouched.

## Scoring

### Match winner

- **Hit rate** — pick with probability > 0.5 won
- **Brier** — \((1 - p_{\text{actual winner}})^2\), averaged
- **Margin error** — mean absolute error on predicted winning margin

Baselines: ladder / ranking proxy, coin flip (Brier 0.25), optional manual bookmaker probs in `data/baseline_odds.json`.

### Top run scorer / most economical

- **Exact hit rate** — pick equals official result player
- **Optional Brier** — only over the candidate set frozen on the pre-first-ball version
- Ties: define up front (recommended: count as 0.5 hit if the pick is one of the tied players; document in `EXPERIMENT.md`)

Baselines examples:

- Top runs: highest BBL season average among named XI; or opener-only heuristic
- Most economical: lowest season economy among bowlers in the XI (min overs filter applied the same way)

## Schedule (suggested)

GitHub cron is UTC. Adjust for AEDT during December–January.

| Run | Purpose |
|---|---|
| Morning | Overnight news + score finished games |
| Midday / afternoon | Catch XI news |
| From 15:00 AEDT | Every 15 minutes; hold/poll for the toss XI through first ball |

BBL is denser than a World Cup. Expect free-tier pressure. If quota fails, fail the job visibly and re-run later — do not silently skip markets.

Suggested lookahead: **12 hours** (morning-of for typical evening first balls). For player markets prefer versions made after likely XI / squad availability (still before the first ball). Multiple versions per match are expected; only the latest pre-first-ball version scores.

## Setup

1. Create a new GitHub repo and push this project.
2. Get a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).
3. Add repo secret `GEMINI_API_KEY`.
4. Actions → General → Workflow permissions → **Read and write**.
5. Pin `requirements.txt` before the first scheduled run. Confirm the installed version in the workflow log.
6. Dry-run the workflow with a live call. Confirm it **fails** if you temporarily break the API path.
7. Load the season into `data/fixtures.json` (true UTC first-ball times, venues, teams). Finals start as TBA; the scheduled runner auto-fills teams/venue/`first_ball_utc` from official announcements (fill-blanks only; never overwrites named sides).
8. Enable the watchdog workflow or external alert before opening day.

Optional: repo variable `GEMINI_MODEL` (default `gemini-3.8-flash`).

## Watching results

1. Live HTML: https://emmaa1009-collab.github.io/BBL-predictor/
2. `SCOREBOARD.md` on GitHub

Refresh HTML without Gemini:

```bash
python src/run.py --docs-only
```

## Cost

Designed for Gemini free tier + GitHub Actions. Three markets × dense BBL slate can burn quota fast. Prefer fewer daily runs over silent partial success. Record `refuse` when evidence is thin instead of burning retries on bad cards.

## Limitations

- Small-ish sample per season; one cluster of upsets moves Brier a lot.
- Player markets are high-entropy: late XI changes, impact subs, and shared overs make exact hits hard. That is expected — report them separately. Candidate lists are 6–10 names from the full available XI/squad; most-economical is not limited to specialist bowlers.
- Most-economical eligibility stays **2.0 overs** for the rest of BBL|16 so scored cards remain comparable.
- Weather / pitch notes from search are uneven; store what the agent used in `conditions_notes`.
- Result lookup via search can lag or confuse dual fixtures; locking rules exist for that.
- Free-tier rate limits and occasional Actions cron delay can create `missed` markets. Misses stay misses.

## Incident log

Keep a running section in `EXPERIMENT.md`:

- dependency bumps
- failed runs inside the season window
- any `missed` markets and why
- final verdict when the season ends

If the schedule ever “succeeds” while forecasts stop, mark the experiment **FAILED** the same way the RLWC run was closed. Do not invent a completed season from a partial board.
