#!/usr/bin/env python3
"""BBL Predictor: predict, record, score, and refresh the scoreboard.

Fail-loud on API/schema errors. Append-only predictions. No post-first-ball forecasts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
DATA = ROOT / "data"
FIXTURES_PATH = DATA / "fixtures.json"
PREDICTIONS_DIR = DATA / "predictions"
RESULTS_DIR = DATA / "results"
BASELINE_ODDS_PATH = DATA / "baseline_odds.json"
SCOREBOARD_MD = ROOT / "SCOREBOARD.md"
DOCS_DIR = ROOT / "docs"
SCOREBOARD_JSON = DOCS_DIR / "scoreboard.json"

SDK_VERSION = "google-genai==2.34.0"
DEFAULT_MODEL = "gemini-3.8-flash"
FALLBACK_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")
LOOKAHEAD_HOURS = 12
MIN_VERSION_GAP_HOURS = 3
XI_LOCK_MINUTES = 40
XI_HOLD_LEAD_MINUTES = 150
XI_POLL_SECONDS = 45
MIN_CANDIDATES = 6
MIN_OVERS_DEFAULT = 2.0
RESULT_LOCK_HOURS = 24
GEMINI_RETRY_SECONDS = (15, 30, 60)
SEASON_START = datetime(2026, 12, 12, tzinfo=timezone.utc)
SEASON_END = datetime(2027, 1, 27, tzinfo=timezone.utc)
FINALS_STAGES = frozenset({"qualifier", "knockout", "challenger", "final"})
FINALS_RESOLVE_LEAD_HOURS = 5 * 24
BBL_TEAMS = frozenset(
    {
        "Adelaide Strikers",
        "Brisbane Heat",
        "Hobart Hurricanes",
        "Melbourne Renegades",
        "Melbourne Stars",
        "Perth Scorchers",
        "Sydney Sixers",
        "Sydney Thunder",
    }
)


class FatalError(Exception):
    """Unrecoverable pipeline failure — must exit non-zero."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_utc(value: str) -> datetime:
    value = value.strip().replace(" ", "T")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_fixtures_doc() -> dict[str, Any]:
    if not FIXTURES_PATH.exists():
        raise FatalError(f"Missing curated fixtures: {FIXTURES_PATH}")
    data = load_json(FIXTURES_PATH)
    fixtures = data.get("fixtures")
    if not isinstance(fixtures, list) or not fixtures:
        raise FatalError("fixtures.json has no fixtures list")
    return data


def load_fixtures() -> list[dict[str, Any]]:
    return load_fixtures_doc()["fixtures"]


def save_fixtures_doc(doc: dict[str, Any]) -> None:
    write_json(FIXTURES_PATH, doc)


def fixture_predictable(fx: dict[str, Any]) -> bool:
    return bool(fx.get("home") and fx.get("away"))


def venue_is_tba(venue: Any) -> bool:
    text = str(venue or "").strip()
    return text == "" or text.upper() == "TBA"


def finals_needs_fill(fx: dict[str, Any]) -> bool:
    if fx.get("stage") not in FINALS_STAGES:
        return False
    return (not fx.get("home")) or (not fx.get("away")) or venue_is_tba(fx.get("venue"))


def normalize_team_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(name or "").strip())
    cleaned = re.sub(r"\s+Men$", "", cleaned, flags=re.IGNORECASE).strip()
    aliases = {
        "strikers": "Adelaide Strikers",
        "adelaide strikers": "Adelaide Strikers",
        "heat": "Brisbane Heat",
        "brisbane heat": "Brisbane Heat",
        "hurricanes": "Hobart Hurricanes",
        "hobart hurricanes": "Hobart Hurricanes",
        "renegades": "Melbourne Renegades",
        "melbourne renegades": "Melbourne Renegades",
        "stars": "Melbourne Stars",
        "melbourne stars": "Melbourne Stars",
        "scorchers": "Perth Scorchers",
        "perth scorchers": "Perth Scorchers",
        "sixers": "Sydney Sixers",
        "sydney sixers": "Sydney Sixers",
        "thunder": "Sydney Thunder",
        "sydney thunder": "Sydney Thunder",
    }
    key = cleaned.lower()
    if key in aliases:
        return aliases[key]
    for team in BBL_TEAMS:
        if team.lower() == key:
            return team
    return cleaned


def apply_finals_update(fx: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Fill blanks only. Never overwrite named teams or a non-TBA venue."""
    was_incomplete = finals_needs_fill(fx)
    changed: dict[str, Any] = {}
    home = update.get("home")
    away = update.get("away")
    venue = update.get("venue")
    first_ball = update.get("first_ball_utc")

    if home and not fx.get("home"):
        home_n = normalize_team_name(str(home))
        if home_n not in BBL_TEAMS:
            raise FatalError(f"Unknown finals home team for {fx.get('match_id')}: {home}")
        fx["home"] = home_n
        changed["home"] = home_n
    if away and not fx.get("away"):
        away_n = normalize_team_name(str(away))
        if away_n not in BBL_TEAMS:
            raise FatalError(f"Unknown finals away team for {fx.get('match_id')}: {away}")
        fx["away"] = away_n
        changed["away"] = away_n
    if fx.get("home") and fx.get("away") and fx["home"] == fx["away"]:
        raise FatalError(f"Finals home and away identical for {fx.get('match_id')}")

    if venue and venue_is_tba(fx.get("venue")) and not venue_is_tba(venue):
        fx["venue"] = str(venue).strip()
        changed["venue"] = fx["venue"]

    # While the slot is still incomplete, adopt an announced first-ball time.
    if was_incomplete and first_ball:
        try:
            new_fb = iso_z(parse_utc(str(first_ball)))
        except Exception as exc:  # noqa: BLE001
            raise FatalError(f"Invalid first_ball_utc in finals update: {first_ball}") from exc
        if new_fb != fx.get("first_ball_utc"):
            fx["first_ball_utc"] = new_fb
            changed["first_ball_utc"] = new_fb

    return changed


def should_attempt_finals_resolve(fixtures: list[dict[str, Any]], now: datetime) -> bool:
    unresolved = [fx for fx in fixtures if finals_needs_fill(fx)]
    if not unresolved:
        return False
    nearest = min(parse_utc(fx["first_ball_utc"]) for fx in unresolved)
    return now >= nearest - timedelta(hours=FINALS_RESOLVE_LEAD_HOURS)


def build_finals_resolve_prompt(unresolved: list[dict[str, Any]]) -> str:
    slots = []
    for fx in unresolved:
        slots.append(
            {
                "match_id": fx["match_id"],
                "stage": fx.get("stage"),
                "label": fx.get("label"),
                "match_number": fx.get("match_number"),
                "first_ball_utc": fx.get("first_ball_utc"),
                "venue": fx.get("venue"),
                "home": fx.get("home"),
                "away": fx.get("away"),
            }
        )
    return f"""You are updating Men's BBL|16 finals fixture slots that still have TBA / unnamed teams.

Look up official Cricket Australia / bigbash.com.au announcements only.
BBL teams must be one of: {sorted(BBL_TEAMS)}.

Current unresolved slots:
{json.dumps(slots, indent=2)}

Rules:
- Only include a match in updates if the pairing and/or venue is officially announced.
- Do not guess from ladder projections.
- Prefer leaving a field null over inventing it.
- first_ball_utc must be true UTC with Z suffix if known; otherwise null.
- One JSON object only.

Return:
{{
  "updates": [
    {{
      "match_id": "2027-01-19_men_qualifier",
      "confirmed": true,
      "home": "Team or null",
      "away": "Team or null",
      "venue": "Venue or null",
      "first_ball_utc": "2027-01-19T08:30:00Z or null",
      "source": "url or outlet",
      "notes": "string"
    }}
  ]
}}
If nothing is officially announced yet, return {{"updates": []}}.
"""


def resolve_finals(fixtures_doc: dict[str, Any], now: datetime) -> int:
    """Fill TBA finals from official announcements. Returns number of fixtures changed."""
    fixtures = fixtures_doc["fixtures"]
    if not should_attempt_finals_resolve(fixtures, now):
        print("[finals] skip resolve (outside lead window or none TBA)", flush=True)
        return 0

    unresolved = [fx for fx in fixtures if finals_needs_fill(fx)]
    raw = gemini_json(build_finals_resolve_prompt(unresolved), label="finals-resolve")
    updates = raw.get("updates")
    if updates is None:
        raise FatalError("Finals resolve response missing updates array")
    if not isinstance(updates, list):
        raise FatalError("Finals resolve updates must be a list")

    by_id = {fx["match_id"]: fx for fx in fixtures}
    changed_count = 0
    for item in updates:
        if not isinstance(item, dict):
            raise FatalError("Finals update entry must be an object")
        if not item.get("confirmed"):
            continue
        match_id = str(item.get("match_id") or "").strip()
        fx = by_id.get(match_id)
        if fx is None:
            raise FatalError(f"Finals update for unknown match_id: {match_id}")
        if fx.get("stage") not in FINALS_STAGES:
            raise FatalError(f"Finals update target is not a finals stage: {match_id}")
        changed = apply_finals_update(fx, item)
        if changed:
            fx["resolved_at"] = iso_z(now)
            fx["resolved_source"] = str(item.get("source") or "").strip()
            changed_count += 1
            print(f"[finals] filled {match_id}: {changed}", flush=True)

    if changed_count:
        fixtures_doc["fixtures"] = fixtures
        fixtures_doc["finals_last_resolved_at"] = iso_z(now)
        save_fixtures_doc(fixtures_doc)
    else:
        print("[finals] no confirmed fills this run", flush=True)
    return changed_count


def prediction_path(match_id: str) -> Path:
    return PREDICTIONS_DIR / f"{match_id}.json"


def result_path(match_id: str) -> Path:
    return RESULTS_DIR / f"{match_id}.json"


def load_prediction_doc(match_id: str) -> dict[str, Any]:
    path = prediction_path(match_id)
    if not path.exists():
        return {"match_id": match_id, "versions": []}
    doc = load_json(path)
    if "versions" not in doc or not isinstance(doc["versions"], list):
        raise FatalError(f"Corrupt prediction file: {path}")
    return doc


def save_prediction_doc(doc: dict[str, Any]) -> None:
    write_json(prediction_path(doc["match_id"]), doc)


def latest_pre_first_ball_version(
    doc: dict[str, Any], first_ball: datetime
) -> dict[str, Any] | None:
    eligible: list[dict[str, Any]] = []
    for version in doc.get("versions", []):
        made_at = parse_utc(version["made_at"])
        if made_at < first_ball:
            eligible.append(version)
    if not eligible:
        return None
    return max(eligible, key=lambda v: parse_utc(v["made_at"]))


def model_id() -> str:
    return os.environ.get("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def extract_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise FatalError("Gemini response contained no JSON object")
    payload = json.loads(match.group(0))
    if not isinstance(payload, dict):
        raise FatalError("Gemini JSON was not an object")
    return payload


def normalize_probs(probs: dict[str, float]) -> dict[str, float]:
    cleaned = {str(k): float(v) for k, v in probs.items() if float(v) > 0}
    total = sum(cleaned.values())
    if total <= 0:
        raise FatalError("Player market probs sum to zero")
    return {k: v / total for k, v in cleaned.items()}


def _research_constraints(version: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    research = version.get("research") or {}
    unavailable = {
        str(row.get("name") or "").strip()
        for row in (research.get("unavailable_players") or [])
        if str(row.get("name") or "").strip()
    }
    bat_pool = {str(n).strip() for n in (research.get("batting_pool") or []) if str(n).strip()}
    bowl_pool = {str(n).strip() for n in (research.get("bowling_pool") or []) if str(n).strip()}
    return unavailable, bat_pool, bowl_pool


def validate_prediction_version(version: dict[str, Any], fx: dict[str, Any]) -> dict[str, Any]:
    markets = version.get("markets")
    if not isinstance(markets, dict):
        raise FatalError("Prediction missing markets object")

    unavailable, bat_pool, bowl_pool = _research_constraints(version)

    winner = markets.get("winner")
    if not isinstance(winner, dict):
        raise FatalError("Prediction missing winner market")
    status = winner.get("status", "ok")
    if status == "ok":
        home_p = float(winner["home_win_prob"])
        away_p = float(winner["away_win_prob"])
        if not (0.0 <= home_p <= 1.0 and 0.0 <= away_p <= 1.0):
            raise FatalError("Winner probs out of range")
        total = home_p + away_p
        if abs(total - 1.0) > 0.05:
            raise FatalError(f"Winner probs must sum ~1, got {total}")
        home_p, away_p = home_p / total, away_p / total
        predicted = winner.get("predicted_winner") or ("home" if home_p >= away_p else "away")
        if predicted not in {"home", "away"}:
            raise FatalError("predicted_winner must be home or away")
        markets["winner"] = {
            "status": "ok",
            "home_win_prob": round(home_p, 4),
            "away_win_prob": round(away_p, 4),
            "predicted_margin": int(winner.get("predicted_margin", 0)),
            "predicted_winner": predicted,
            "reasoning": str(winner.get("reasoning", "")).strip(),
        }
    elif status in {"refuse", "missed"}:
        markets["winner"] = {
            "status": status,
            "reason": str(winner.get("reason", "")).strip() or status,
        }
    else:
        raise FatalError(f"Unknown winner status: {status}")

    for key in ("top_runs", "most_economical"):
        market = markets.get(key)
        if not isinstance(market, dict):
            raise FatalError(f"Prediction missing {key} market")
        m_status = market.get("status", "ok")
        if m_status == "ok":
            candidates = [str(c).strip() for c in market.get("candidates", []) if str(c).strip()]
            if len(candidates) < 2:
                raise FatalError(f"{key} requires at least 2 candidates")
            pool = bat_pool if key == "top_runs" else bowl_pool
            pick = str(market.get("pick", "")).strip()
            if pick not in candidates:
                raise FatalError(f"{key} pick not in candidate set")
            banned = [n for n in candidates + [pick] if n in unavailable]
            if banned:
                raise FatalError(
                    f"{key} includes unavailable player(s) from research: {banned}"
                )
            if pool:
                outside = [n for n in candidates + [pick] if n not in pool]
                if outside:
                    raise FatalError(
                        f"{key} players not in eligible research pool: {outside}"
                    )
            raw_probs = market.get("probs") or {c: 1.0 for c in candidates}
            if not isinstance(raw_probs, dict):
                raise FatalError(f"{key} probs must be an object")
            # Keep only candidates; fill missing with epsilon then normalise.
            probs = {c: float(raw_probs.get(c, 0.0)) for c in candidates}
            if pick not in probs or probs[pick] <= 0:
                probs[pick] = max(probs.values()) if probs else 1.0
            probs = normalize_probs(probs)
            out: dict[str, Any] = {
                "status": "ok",
                "candidates": candidates,
                "pick": pick,
                "probs": {k: round(v, 4) for k, v in probs.items()},
                "reasoning": str(market.get("reasoning", "")).strip(),
            }
            if key == "most_economical":
                out["min_overs"] = float(market.get("min_overs", MIN_OVERS_DEFAULT))
            markets[key] = out
        elif m_status in {"refuse", "missed"}:
            markets[key] = {
                "status": m_status,
                "reason": str(market.get("reason", "")).strip() or m_status,
            }
            if key == "most_economical":
                markets[key]["min_overs"] = float(market.get("min_overs", MIN_OVERS_DEFAULT))
        else:
            raise FatalError(f"Unknown {key} status: {m_status}")

    version["markets"] = markets
    version["first_ball_utc"] = fx["first_ball_utc"]
    version["venue"] = fx.get("venue") or version.get("venue") or ""
    version.setdefault("conditions_notes", "")
    return version


def player_shortlists_too_thin(version: dict[str, Any]) -> list[str]:
    """Markets whose candidate list is shorter than MIN_CANDIDATES despite a large enough pool."""
    _, bat_pool, bowl_pool = _research_constraints(version)
    thin: list[str] = []
    markets = version.get("markets") or {}
    for key, pool in (("top_runs", bat_pool), ("most_economical", bowl_pool)):
        market = markets.get(key) or {}
        if market.get("status") != "ok":
            continue
        needed = min(MIN_CANDIDATES, len(pool)) if pool else MIN_CANDIDATES
        candidates = [str(c).strip() for c in (market.get("candidates") or []) if str(c).strip()]
        if len(pool) >= MIN_CANDIDATES and len(candidates) < needed:
            thin.append(key)
    return thin


def build_predict_prompt(fx: dict[str, Any], *, research_text: str) -> str:
    return f"""You are forecasting Men's Big Bash League (BBL|16) markets BEFORE the first ball.

Match id: {fx['match_id']}
Home: {fx['home']}
Away: {fx['away']}
Venue: {fx.get('venue')}
First ball (UTC): {fx['first_ball_utc']}
Match number: {fx.get('match_number')}

RESEARCH CONTEXT (scraped from public ESPN + Open-Meteo; this is your primary evidence):
\"\"\"
{research_text}
\"\"\"

Use the research context above for squads / availability, BBL|16 season form, venue, weather, head-to-head, and preview notes.
If the research says OFFICIAL XI LOCKED, treat that XI as ground truth for player markets — ignore earlier squad guesses.
Otherwise official XIs typically lock at the toss (~30 minutes before first ball); use the listed squad / likely XI and say so in reasoning.
You may use general cricket knowledge only to interpret the research — do not invent availability contradictions.

HARD RULES:
- If the research or your knowledge shows live or final scorecard stats for THIS match, refuse all markets.
- NEVER pick anyone listed under UNAVAILABLE / DO NOT PICK (includes designated fielders).
- top_runs candidates/pick must come from ELIGIBLE top-runs pool when that pool is present.
- most_economical candidates/pick must come from ELIGIBLE most-economical pool when that pool is present.
- Player-market pools are the full available squad or official XI. Do not drop a player only because their listed role is batter, bowler, or allrounder. Part-timers can win most-economical once they bowl 2.0 overs; designated bowlers can top-score.
- Rank player markets from BBL|16 season form in the research (runs, strike rate, overs, economy). Do not default to famous names or last season's reputation when this season's figures disagree.
- For top_runs and most_economical, return 6–10 candidates when the eligible pool has at least 6 names. Include players from BOTH teams. Avoid repeating the same specialist shortlist every match.
- Do not invent players. Candidate sets must be named players from the provided squads / official XI when present.
- Prefer refuse over a thin guess.
- Put weather / pitch / dew conclusions into conditions_notes.
- One JSON object only. No markdown.

Return JSON with this shape:
{{
  "conditions_notes": "string",
  "markets": {{
    "winner": {{
      "status": "ok" | "refuse",
      "reason": "if refuse",
      "home_win_prob": 0.0-1.0,
      "away_win_prob": 0.0-1.0,
      "predicted_margin": integer runs for predicted winner,
      "predicted_winner": "home" | "away",
      "reasoning": "string"
    }},
    "top_runs": {{
      "status": "ok" | "refuse",
      "reason": "if refuse",
      "candidates": ["Player", "..."],
      "pick": "Player in candidates",
      "probs": {{"Player": 0.2}},
      "reasoning": "string"
    }},
    "most_economical": {{
      "status": "ok" | "refuse",
      "reason": "if refuse",
      "min_overs": 2.0,
      "candidates": ["Bowler", "..."],
      "pick": "Bowler in candidates",
      "probs": {{"Bowler": 0.2}},
      "reasoning": "string"
    }}
  }}
}}
"""


def _is_retryable_gemini_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "429",
            "resource_exhausted",
            "quota",
            "503",
            "unavailable",
            "high demand",
            "temporarily",
            "try again later",
            "deadline exceeded",
            "502",
            "504",
        )
    )


def _candidate_models() -> list[str]:
    primary = model_id()
    models = [primary]
    for fb in FALLBACK_MODELS:
        if fb not in models:
            models.append(fb)
    return models


def gemini_json_with_model(prompt: str, *, label: str) -> tuple[dict[str, Any], str]:
    """Call Gemini without Google Search, falling back on sustained 503/429."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise FatalError("GEMINI_API_KEY is not set")

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:  # noqa: BLE001
        raise FatalError(f"Failed to import google-genai ({SDK_VERSION}): {exc}") from exc

    client = genai.Client(api_key=api_key)
    models = _candidate_models()
    last_exc: BaseException | None = None

    for idx, model in enumerate(models):
        retry_schedule = GEMINI_RETRY_SECONDS if idx == 0 else (15, 30)
        attempts = len(retry_schedule) + 1
        print(f"[gemini] {label} model={model} sdk={SDK_VERSION} search=off", flush=True)
        for attempt in range(1, attempts + 1):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.2),
                )
                text = getattr(response, "text", None)
                if not text:
                    try:
                        parts = response.candidates[0].content.parts
                        text = "".join(getattr(p, "text", "") or "" for p in parts)
                    except Exception as exc:  # noqa: BLE001
                        raise FatalError(
                            f"Gemini returned empty response ({label}): {exc}"
                        ) from exc
                if not text or not str(text).strip():
                    raise FatalError(f"Gemini returned empty text ({label})")
                try:
                    return extract_json_object(str(text)), model
                except Exception as exc:  # noqa: BLE001
                    raise FatalError(f"Gemini schema/parse failure ({label}): {exc}") from exc
            except FatalError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if not _is_retryable_gemini_error(exc):
                    raise FatalError(f"Gemini API call failed ({label}, {model}): {exc}") from exc
                if attempt >= attempts:
                    break
                wait_for = retry_schedule[min(attempt - 1, len(retry_schedule) - 1)]
                print(
                    f"[gemini] {label} ({model}) transient error "
                    f"(attempt {attempt}/{attempts}); sleeping {wait_for}s: {exc}",
                    flush=True,
                )
                time.sleep(wait_for)
        if idx + 1 < len(models):
            print(
                f"[gemini] {label} {model} exhausted retries; falling back to {models[idx + 1]}",
                flush=True,
            )

    raise FatalError(f"Gemini API call failed ({label}): {last_exc}")


def gemini_json(prompt: str, *, label: str) -> dict[str, Any]:
    parsed, _ = gemini_json_with_model(prompt, label=label)
    return parsed


def in_xi_lock_window(first_ball: datetime, now: datetime) -> bool:
    return first_ball - timedelta(minutes=XI_LOCK_MINUTES) <= now < first_ball


def has_xi_locked_version(doc: dict[str, Any]) -> bool:
    for version in doc.get("versions") or []:
        if (version.get("research") or {}).get("xi_locked"):
            return True
    return False


def should_write_new_version(
    doc: dict[str, Any],
    first_ball: datetime,
    now: datetime,
    *,
    xi_ready: bool = False,
    in_xi_window: bool = False,
) -> bool:
    if now >= first_ball:
        return False
    versions = doc.get("versions") or []
    if not versions:
        return True
    # Final T-40m pass: only write when an official XI is available and not yet locked.
    if in_xi_window:
        return bool(xi_ready) and not has_xi_locked_version(doc)
    latest = max(versions, key=lambda v: parse_utc(v["made_at"]))
    age = now - parse_utc(latest["made_at"])
    return age >= timedelta(hours=MIN_VERSION_GAP_HOURS)


def _resolve_official_xi(fx: dict[str, Any], research: dict[str, Any]) -> dict[str, Any] | None:
    """Prefer cricket.com.au Teams XI; fall back to ESPN starters when published."""
    from ca_xi import CaXiError, apply_xi_lock, extract_espn_roster_xi, fetch_match_xi

    home = str(fx["home"])
    away = str(fx["away"])
    try:
        xi = fetch_match_xi(
            home=home,
            away=away,
            first_ball_utc=str(fx["first_ball_utc"]),
            match_number=fx.get("match_number"),
            fixture_id=fx.get("ca_fixture_id"),
        )
        if xi.get("status") == "ready":
            return apply_xi_lock(research, xi, home=home, away=away)
        gaps = list(research.get("gaps") or [])
        gaps.append(f"cricket.com.au Teams XI still TBA at T-{XI_LOCK_MINUTES}m check")
        research["gaps"] = gaps
        research["xi_status"] = "tba"
        research["ca_fixture_id"] = xi.get("fixture_id")
    except CaXiError as exc:
        gaps = list(research.get("gaps") or [])
        gaps.append(f"cricket.com.au XI: {exc}")
        research["gaps"] = gaps
        research["xi_status"] = "error"

    # ESPN usually only publishes starters after the match starts; still try.
    try:
        from espn_results import fetch_summary

        event_id = research.get("espn_event_id")
        if event_id:
            summary = fetch_summary(str(event_id))
            espn_xi = extract_espn_roster_xi(summary)
            if espn_xi and espn_xi.get("status") == "ready":
                espn_xi["home"]["team"] = home
                espn_xi["away"]["team"] = away
                return apply_xi_lock(research, espn_xi, home=home, away=away)
    except Exception as exc:  # noqa: BLE001
        gaps = list(research.get("gaps") or [])
        gaps.append(f"ESPN roster XI fallback: {exc}")
        research["gaps"] = gaps
    return None


def needs_xi_hold(fx: dict[str, Any], now: datetime) -> bool:
    """True when we should keep the job alive and poll for the toss XI."""
    if not fixture_predictable(fx):
        return False
    first_ball = parse_utc(fx["first_ball_utc"])
    if now >= first_ball:
        return False
    if first_ball - now > timedelta(minutes=XI_HOLD_LEAD_MINUTES):
        return False
    doc = load_prediction_doc(fx["match_id"])
    return not has_xi_locked_version(doc)


def predict_match(fx: dict[str, Any], now: datetime) -> bool:
    """Returns True if a new version was appended."""
    from espn_results import EspnLookupError
    from research_context import gather_research_context

    # Always use a live clock so a held job cannot stamp a stale made_at.
    now = utc_now()
    first_ball = parse_utc(fx["first_ball_utc"])
    if now >= first_ball:
        return False
    if now + timedelta(hours=LOOKAHEAD_HOURS) < first_ball:
        return False
    if not fixture_predictable(fx):
        return False

    xi_window = in_xi_lock_window(first_ball, now)
    doc = load_prediction_doc(fx["match_id"])

    # Peek XI availability inside the lock window before deciding to spend a Gemini call.
    xi_ready = False
    research: dict[str, Any] | None = None
    if xi_window:
        try:
            research = gather_research_context(
                home=str(fx["home"]),
                away=str(fx["away"]),
                venue=fx.get("venue"),
                first_ball_utc=str(fx["first_ball_utc"]),
                match_id=str(fx["match_id"]),
            )
        except EspnLookupError as exc:
            raise FatalError(f"Research context failed for {fx['match_id']}: {exc}") from exc
        locked = _resolve_official_xi(fx, research)
        if locked is not None:
            xi_ready = True
            research = locked
        elif doc.get("versions") and not should_write_new_version(
            doc, first_ball, now, xi_ready=False, in_xi_window=True
        ):
            print(
                f"[predict] skip {fx['match_id']} (T-{XI_LOCK_MINUTES}m waiting for official XI)",
                flush=True,
            )
            return False

    if not should_write_new_version(
        doc, first_ball, now, xi_ready=xi_ready, in_xi_window=xi_window
    ):
        print(f"[predict] skip {fx['match_id']} (recent version exists)", flush=True)
        return False

    if research is None:
        try:
            research = gather_research_context(
                home=str(fx["home"]),
                away=str(fx["away"]),
                venue=fx.get("venue"),
                first_ball_utc=str(fx["first_ball_utc"]),
                match_id=str(fx["match_id"]),
            )
        except EspnLookupError as exc:
            raise FatalError(f"Research context failed for {fx['match_id']}: {exc}") from exc
    elif xi_window and not xi_ready and not doc.get("versions"):
        # First card ever, still inside the XI window, XI unpublished — keep squad research.
        pass

    print(
        f"[research] {fx['match_id']} event={research.get('espn_event_id')} "
        f"squads={len(research.get('squads') or {})} "
        f"previews={len(research.get('previews') or [])} "
        f"news={len(research.get('news') or [])} "
        f"weather={((research.get('weather') or {}).get('status'))} "
        f"xi_locked={bool(research.get('xi_locked'))} "
        f"season_form_matches={((research.get('season_form') or {}).get('matches_used') or 0)}",
        flush=True,
    )

    prompt = build_predict_prompt(fx, research_text=str(research.get("context_text") or ""))
    raw, used_model = gemini_json_with_model(prompt, label=f"predict:{fx['match_id']}")

    def _version_from_raw(payload: dict[str, Any], model: str, made_at: datetime) -> dict[str, Any]:
        return {
            "made_at": iso_z(made_at),
            "model": model,
            "sdk": SDK_VERSION,
            "first_ball_utc": fx["first_ball_utc"],
            "venue": fx.get("venue", ""),
            "conditions_notes": str(payload.get("conditions_notes", "")).strip(),
            "markets": payload.get("markets", {}),
            "research": {
                "gathered_at": research.get("gathered_at"),
                "espn_event_id": research.get("espn_event_id"),
                "sources": research.get("sources") or [],
                "gaps": research.get("gaps") or [],
                "squads": research.get("squads") or {},
                "unavailable_players": research.get("unavailable_players") or [],
                "batting_pool": research.get("batting_pool") or [],
                "bowling_pool": research.get("bowling_pool") or [],
                "season_form_matches": ((research.get("season_form") or {}).get("matches_used") or 0),
                "weather": research.get("weather") or {},
                "xi_locked": bool(research.get("xi_locked")),
                "xi_status": research.get("xi_status"),
                "xi_source": research.get("xi_source"),
                "ca_fixture_id": research.get("ca_fixture_id"),
                "xi_fingerprint": research.get("xi_fingerprint"),
                "xi_toss_result": research.get("xi_toss_result"),
                "xi": research.get("xi"),
                "news_headlines": [
                    {"headline": n.get("headline"), "published": n.get("published")}
                    for n in (research.get("news") or [])
                ],
                "preview_headlines": [
                    {"headline": p.get("headline"), "published": p.get("published")}
                    for p in (research.get("previews") or [])
                ],
            },
        }

    now = utc_now()
    if now >= first_ball:
        print(
            f"[predict] skip {fx['match_id']} (Gemini finished after first ball; no write)",
            flush=True,
        )
        return False
    version = validate_prediction_version(_version_from_raw(raw, used_model, now), fx)
    thin = player_shortlists_too_thin(version)
    if thin:
        print(
            f"[predict] {fx['match_id']} thin candidate lists {thin}; retrying once for 6–10 names",
            flush=True,
        )
        retry_prompt = (
            prompt
            + "\n\nThe previous JSON was rejected because these markets had fewer than "
            + f"{MIN_CANDIDATES} candidates: {', '.join(thin)}. "
            + "Return a complete JSON object again with 6–10 candidates on every ok player market, "
            + "drawn from the eligible pools, including both teams."
        )
        raw, used_model = gemini_json_with_model(
            retry_prompt, label=f"predict-widen:{fx['match_id']}"
        )
        now = utc_now()
        if now >= first_ball:
            print(
                f"[predict] skip {fx['match_id']} (Gemini retry finished after first ball; no write)",
                flush=True,
            )
            return False
        version = validate_prediction_version(_version_from_raw(raw, used_model, now), fx)
        still_thin = player_shortlists_too_thin(version)
        if still_thin:
            print(
                f"[predict] {fx['match_id']} accepting shortlist after retry: {still_thin}",
                flush=True,
            )
    doc.setdefault("match_id", fx["match_id"])
    doc.setdefault("home", fx.get("home"))
    doc.setdefault("away", fx.get("away"))
    doc.setdefault("versions", [])
    # Append-only: never edit prior versions.
    doc["versions"].append(version)
    save_prediction_doc(doc)
    locked_note = " (XI-locked)" if research.get("xi_locked") else ""
    print(f"[predict] wrote version for {fx['match_id']}{locked_note}", flush=True)
    return True


def hold_for_xi_locks(fixtures: list[dict[str, Any]]) -> int:
    """Stay alive from T-150m and poll until each due match has an XI-locked card or first ball."""
    written = 0
    while True:
        now = utc_now()
        pending = [fx for fx in fixtures if needs_xi_hold(fx, now)]
        if not pending:
            return written
        ids = [fx["match_id"] for fx in pending]
        print(f"[xi-hold] polling official XI for {ids}", flush=True)
        for fx in pending:
            if predict_match(fx, now):
                written += 1
        now = utc_now()
        pending = [fx for fx in fixtures if needs_xi_hold(fx, now)]
        if not pending:
            return written
        soonest = min(parse_utc(fx["first_ball_utc"]) for fx in pending)
        remaining = (soonest - now).total_seconds()
        if remaining <= 0:
            return written
        sleep_for = min(float(XI_POLL_SECONDS), max(1.0, remaining - 5.0))
        print(
            f"[xi-hold] waiting {sleep_for:.0f}s "
            f"(soonest first ball in {remaining / 60.0:.1f}m)",
            flush=True,
        )
        time.sleep(sleep_for)


def mark_missed_markets(fx: dict[str, Any], now: datetime) -> bool:
    """After first ball, record missed markets that never received a pre-ball version."""
    first_ball = parse_utc(fx["first_ball_utc"])
    if now < first_ball:
        return False
    if not fixture_predictable(fx):
        return False

    doc = load_prediction_doc(fx["match_id"])
    scored = latest_pre_first_ball_version(doc, first_ball)
    if scored is not None:
        return False

    # Only mark missed once.
    for version in doc.get("versions", []):
        markets = version.get("markets") or {}
        if all(
            (markets.get(k) or {}).get("status") == "missed"
            for k in ("winner", "top_runs", "most_economical")
        ):
            return False

    missed_version = {
        "made_at": iso_z(min(now, first_ball)),
        "model": "n/a",
        "sdk": SDK_VERSION,
        "first_ball_utc": fx["first_ball_utc"],
        "venue": fx.get("venue", ""),
        "conditions_notes": "Window missed; no pre-first-ball forecast.",
        "markets": {
            "winner": {"status": "missed", "reason": "No pre-first-ball prediction"},
            "top_runs": {"status": "missed", "reason": "No pre-first-ball prediction"},
            "most_economical": {
                "status": "missed",
                "reason": "No pre-first-ball prediction",
                "min_overs": MIN_OVERS_DEFAULT,
            },
        },
        "administrative": True,
    }
    # made_at must be before first ball for scoring eligibility of the missed marker itself.
    if parse_utc(missed_version["made_at"]) >= first_ball:
        missed_version["made_at"] = iso_z(first_ball - timedelta(seconds=1))

    doc.setdefault("match_id", fx["match_id"])
    doc.setdefault("home", fx.get("home"))
    doc.setdefault("away", fx.get("away"))
    doc.setdefault("versions", [])
    doc["versions"].append(missed_version)
    save_prediction_doc(doc)
    print(f"[missed] marked {fx['match_id']}", flush=True)
    return True


def load_result(match_id: str) -> dict[str, Any] | None:
    path = result_path(match_id)
    if not path.exists():
        return None
    return load_json(path)


def validate_result_payload(raw: dict[str, Any], fx: dict[str, Any]) -> dict[str, Any]:
    status = raw.get("status")
    if status in {"unavailable", "in_progress"}:
        return {"status": status, "match_id": fx["match_id"]}
    if status != "final":
        raise FatalError(f"Unknown result status for {fx['match_id']}: {status}")

    winner = raw.get("winner")
    if winner not in {"home", "away", "tie", "no_result"}:
        raise FatalError(f"Invalid result winner for {fx['match_id']}")

    top_runs = raw.get("top_runs") or {}
    most_economical = raw.get("most_economical") or {}
    if not isinstance(top_runs, dict) or not isinstance(most_economical, dict):
        raise FatalError("Result player markets must be objects")

    result = {
        "match_id": fx["match_id"],
        "home_score": int(raw["home_score"]),
        "away_score": int(raw["away_score"]),
        "winner": winner,
        "margin": int(raw.get("margin") or abs(int(raw["home_score"]) - int(raw["away_score"]))),
        "top_runs": top_runs,
        "most_economical": most_economical,
        "locked": False,
        "source": str(raw.get("source", "")).strip(),
        "notes": str(raw.get("notes", "")).strip(),
        "looked_up_at": iso_z(utc_now()),
        "status": "final",
    }
    return result


def results_agree(a: dict[str, Any], b: dict[str, Any]) -> bool:
    keys = ("home_score", "away_score", "winner", "margin")
    return all(a.get(k) == b.get(k) for k in keys)


def fetch_result_for_match(fx: dict[str, Any], now: datetime) -> bool:
    """Lookup/update result via ESPN. Returns True if a write was attempted successfully."""
    from espn_results import EspnLookupError, lookup_match_result

    first_ball = parse_utc(fx["first_ball_utc"])
    if now < first_ball + timedelta(hours=3):
        return False
    if not fixture_predictable(fx):
        return False

    existing = load_result(fx["match_id"])
    if existing and existing.get("locked"):
        return False

    try:
        raw = lookup_match_result(
            home=str(fx["home"]),
            away=str(fx["away"]),
            first_ball_utc=str(fx["first_ball_utc"]),
            min_overs=MIN_OVERS_DEFAULT,
        )
    except EspnLookupError as exc:
        print(f"[result] {fx['match_id']} ESPN lookup failed: {exc}", flush=True)
        pending = {
            "match_id": fx["match_id"],
            "status": "unavailable",
            "locked": False,
            "looked_up_at": iso_z(now),
            "source": "espn",
            "notes": str(exc),
        }
        if existing and existing.get("status") == "final" and not existing.get("locked"):
            return True
        write_json(result_path(fx["match_id"]), pending)
        return True

    parsed = validate_result_payload(raw, fx)
    if parsed.get("status") != "final":
        print(f"[result] {fx['match_id']} not final ({parsed.get('status')})", flush=True)
        pending = {
            "match_id": fx["match_id"],
            "status": parsed.get("status", "unavailable"),
            "locked": False,
            "looked_up_at": iso_z(now),
            "source": raw.get("source", "espn"),
            "notes": raw.get("notes", ""),
        }
        if existing and existing.get("status") == "final" and not existing.get("locked"):
            return True
        write_json(result_path(fx["match_id"]), pending)
        return True

    lock = False
    if existing and existing.get("status") == "final" and results_agree(existing, parsed):
        lock = True
    if now >= first_ball + timedelta(hours=RESULT_LOCK_HOURS):
        lock = True
    parsed["locked"] = lock
    parsed["looked_up_at"] = iso_z(now)
    if existing and existing.get("status") == "final":
        parsed["prior_lookup"] = {
            "home_score": existing.get("home_score"),
            "away_score": existing.get("away_score"),
            "winner": existing.get("winner"),
            "looked_up_at": existing.get("looked_up_at"),
        }
    write_json(result_path(fx["match_id"]), parsed)
    print(f"[result] wrote {fx['match_id']} locked={lock} via ESPN", flush=True)
    return True


def format_actual_top_runs(block: dict[str, Any] | None) -> str:
    """e.g. 'Josh Philippe 94' or 'Bracewell / Turner 63'."""
    if not isinstance(block, dict):
        return ""
    runs = block.get("runs")
    runs_s = f" {int(runs)}" if isinstance(runs, (int, float)) else ""
    if "tied_players" in block:
        names = " / ".join(str(p) for p in (block.get("tied_players") or []) if p)
        return f"{names}{runs_s}".strip()
    player = str(block.get("player") or "").strip()
    if not player:
        return ""
    return f"{player}{runs_s}".strip()


def format_actual_most_economical(block: dict[str, Any] | None) -> str:
    """e.g. 'Joel Davies 4.00 (2.0 ov)'."""
    if not isinstance(block, dict):
        return ""
    economy = block.get("economy")
    overs = block.get("overs")
    bits: list[str] = []
    if isinstance(economy, (int, float)):
        bits.append(f"{float(economy):.2f}")
    if isinstance(overs, (int, float)):
        bits.append(f"({float(overs):g} ov)")
    stats = " ".join(bits)
    if "tied_players" in block:
        names = " / ".join(str(p) for p in (block.get("tied_players") or []) if p)
        return f"{names} {stats}".strip()
    player = str(block.get("player") or "").strip()
    if not player:
        return ""
    return f"{player} {stats}".strip()


def format_player_market_cell(
    market: dict[str, Any] | None,
    result_block: dict[str, Any] | None,
    *,
    kind: str,
    score: dict[str, Any] | None = None,
) -> str:
    """Prediction pick, and on miss (or half) the actual winner + figure."""
    market = market or {}
    if market.get("status") == "ok":
        pick = str(market.get("pick") or "").strip() or "—"
    else:
        pick = str(market.get("status") or "pending")

    if kind == "top_runs":
        actual = format_actual_top_runs(result_block)
    else:
        actual = format_actual_most_economical(result_block)

    hit = None if not isinstance(score, dict) else score.get("hit")
    if actual and isinstance(hit, (int, float)) and float(hit) < 1.0:
        return f"{pick} → {actual}"
    if actual and isinstance(hit, (int, float)) and float(hit) >= 1.0:
        # Hit: still show the figure so the board carries the scoreline.
        if kind == "top_runs":
            runs = (result_block or {}).get("runs")
            if isinstance(runs, (int, float)):
                return f"{pick} {int(runs)}"
        else:
            economy = (result_block or {}).get("economy")
            overs = (result_block or {}).get("overs")
            extra = f" {float(economy):.2f}" if isinstance(economy, (int, float)) else ""
            if isinstance(overs, (int, float)):
                extra += f" ({float(overs):g} ov)"
            return f"{pick}{extra}".strip()
    return pick


def player_hit(pick: str, result_block: dict[str, Any]) -> float | None:
    if not pick or not result_block:
        return None
    if "tied_players" in result_block:
        tied = [str(p) for p in result_block.get("tied_players") or []]
        if pick in tied:
            return 0.5
        return 0.0
    player = str(result_block.get("player") or "").strip()
    if not player:
        return None
    return 1.0 if pick == player else 0.0


def score_winner(market: dict[str, Any], result: dict[str, Any]) -> dict[str, Any] | None:
    if market.get("status") != "ok":
        return None
    actual = result.get("winner")
    if actual not in {"home", "away"}:
        return {"status": "unscored", "reason": f"result winner={actual}"}
    p_actual = (
        float(market["home_win_prob"]) if actual == "home" else float(market["away_win_prob"])
    )
    pick = market.get("predicted_winner")
    hit = 1.0 if pick == actual else 0.0
    # Also treat prob>0.5 side as the hit-rate pick if predicted_winner missing.
    if pick not in {"home", "away"}:
        pick = "home" if float(market["home_win_prob"]) > 0.5 else "away"
        hit = 1.0 if pick == actual else 0.0
    brier = (1.0 - p_actual) ** 2
    margin_err = abs(int(market.get("predicted_margin", 0)) - int(result.get("margin", 0)))
    return {
        "hit": hit,
        "brier": brier,
        "margin_error": margin_err,
        "predicted_winner": pick,
        "actual_winner": actual,
    }


def score_player_market(market: dict[str, Any], result_block: dict[str, Any]) -> dict[str, Any] | None:
    if market.get("status") != "ok":
        return None
    pick = str(market.get("pick") or "")
    candidates = market.get("candidates") or []
    if pick not in candidates:
        return {"status": "unscored", "reason": "pick not in frozen candidates"}
    hit = player_hit(pick, result_block)
    if hit is None:
        return {"status": "unscored", "reason": "missing result player"}
    out: dict[str, Any] = {"hit": hit, "pick": pick}
    probs = market.get("probs") or {}
    # Optional Brier over frozen candidate set only.
    actual_players: list[str]
    if "tied_players" in result_block:
        actual_players = [p for p in result_block.get("tied_players") or [] if p in candidates]
        if not actual_players:
            out["brier"] = None
            return out
        # Split probability mass across tied actuals inside the candidate set.
        share = 1.0 / len(actual_players)
        brier = 0.0
        for c in candidates:
            p = float(probs.get(c, 0.0))
            o = share if c in actual_players else 0.0
            brier += (p - o) ** 2
        out["brier"] = brier
    else:
        actual = str(result_block.get("player") or "")
        if actual not in candidates:
            out["brier"] = None
            return out
        brier = 0.0
        for c in candidates:
            p = float(probs.get(c, 0.0))
            o = 1.0 if c == actual else 0.0
            brier += (p - o) ** 2
        out["brier"] = brier
    return out


def load_baseline_odds() -> dict[str, Any]:
    if not BASELINE_ODDS_PATH.exists():
        return {}
    data = load_json(BASELINE_ODDS_PATH)
    return data.get("odds") or {}


def mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def build_scoreboard(fixtures: list[dict[str, Any]]) -> dict[str, Any]:
    baseline_odds = load_baseline_odds()
    winner_hits: list[float] = []
    winner_briers: list[float] = []
    winner_margins: list[float] = []
    coin_briers: list[float] = []
    book_briers: list[float] = []
    top_hits: list[float] = []
    top_briers: list[float] = []
    econ_hits: list[float] = []
    econ_briers: list[float] = []
    rows: list[dict[str, Any]] = []
    missed = {"winner": 0, "top_runs": 0, "most_economical": 0}

    for fx in fixtures:
        first_ball = parse_utc(fx["first_ball_utc"])
        pred_doc = load_prediction_doc(fx["match_id"])
        version = latest_pre_first_ball_version(pred_doc, first_ball)
        result = load_result(fx["match_id"])
        row: dict[str, Any] = {
            "match_id": fx["match_id"],
            "match_number": fx.get("match_number"),
            "stage": fx.get("stage"),
            "label": fx.get("label"),
            "home": fx.get("home"),
            "away": fx.get("away"),
            "first_ball_utc": fx["first_ball_utc"],
            "venue": fx.get("venue"),
            "predictable": fixture_predictable(fx),
        }
        if not version:
            row["prediction"] = None
        else:
            row["prediction"] = {
                "made_at": version.get("made_at"),
                "model": version.get("model"),
                "markets": version.get("markets"),
            }
            for key in ("winner", "top_runs", "most_economical"):
                if (version.get("markets") or {}).get(key, {}).get("status") == "missed":
                    missed[key] += 1

        if (
            fixture_predictable(fx)
            and result
            and result.get("status") == "final"
            and version
        ):
            markets = version.get("markets") or {}
            w = score_winner(markets.get("winner") or {}, result)
            if w and "hit" in w:
                winner_hits.append(float(w["hit"]))
                winner_briers.append(float(w["brier"]))
                winner_margins.append(float(w["margin_error"]))
                coin_briers.append(0.25)
                book = baseline_odds.get(fx["match_id"])
                if isinstance(book, dict) and "home_win_prob" in book:
                    p = float(book["home_win_prob"])
                    p_actual = p if result["winner"] == "home" else 1.0 - p
                    book_briers.append((1.0 - p_actual) ** 2)
                row["score_winner"] = w
            t = score_player_market(markets.get("top_runs") or {}, result.get("top_runs") or {})
            if t and "hit" in t:
                top_hits.append(float(t["hit"]))
                if t.get("brier") is not None:
                    top_briers.append(float(t["brier"]))
                row["score_top_runs"] = t
            e = score_player_market(
                markets.get("most_economical") or {}, result.get("most_economical") or {}
            )
            if e and "hit" in e:
                econ_hits.append(float(e["hit"]))
                if e.get("brier") is not None:
                    econ_briers.append(float(e["brier"]))
                row["score_most_economical"] = e

        row["result"] = result
        rows.append(row)

    summary = {
        "generated_at": iso_z(utc_now()),
        "markets": {
            "winner": {
                "n": len(winner_hits),
                "hit_rate": mean(winner_hits),
                "brier": mean(winner_briers),
                "margin_mae": mean(winner_margins),
                "baseline_coin_brier": mean(coin_briers),
                "baseline_book_brier": mean(book_briers),
                "missed": missed["winner"],
            },
            "top_runs": {
                "n": len(top_hits),
                "hit_rate": mean(top_hits),
                "brier": mean(top_briers),
                "missed": missed["top_runs"],
            },
            "most_economical": {
                "n": len(econ_hits),
                "hit_rate": mean(econ_hits),
                "brier": mean(econ_briers),
                "missed": missed["most_economical"],
            },
        },
        "matches": rows,
    }
    return summary


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def fmt_num(value: float | None, digits: int = 3) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def render_scoreboard_md(board: dict[str, Any]) -> str:
    markets = board["markets"]
    lines = [
        "# BBL Predictor Scoreboard",
        "",
        f"Generated at `{board['generated_at']}` (UTC).",
        "",
        "Markets are scored separately. Only the latest pre-first-ball version counts.",
        "",
        "## Summary",
        "",
        "| Market | n | Hit rate | Brier | Notes |",
        "|---|---:|---:|---:|---|",
        (
            f"| Match winner | {markets['winner']['n']} | {fmt_pct(markets['winner']['hit_rate'])} | "
            f"{fmt_num(markets['winner']['brier'])} | "
            f"margin MAE {fmt_num(markets['winner']['margin_mae'], 1)}; "
            f"coin {fmt_num(markets['winner']['baseline_coin_brier'])}; "
            f"book {fmt_num(markets['winner']['baseline_book_brier'])}; "
            f"missed {markets['winner']['missed']} |"
        ),
        (
            f"| Top run scorer | {markets['top_runs']['n']} | {fmt_pct(markets['top_runs']['hit_rate'])} | "
            f"{fmt_num(markets['top_runs']['brier'])} | missed {markets['top_runs']['missed']} |"
        ),
        (
            f"| Most economical | {markets['most_economical']['n']} | "
            f"{fmt_pct(markets['most_economical']['hit_rate'])} | "
            f"{fmt_num(markets['most_economical']['brier'])} | "
            f"missed {markets['most_economical']['missed']} |"
        ),
        "",
        "## Matches",
        "",
        "| # | Match | Venue | First ball (UTC) | Winner | Top runs | Econ | Result |",
        "|---:|---|---|---|---|---|---|---|",
    ]
    for row in board["matches"]:
        home = row.get("home") or "TBA"
        away = row.get("away") or "TBA"
        label = row.get("label")
        match_name = f"{home} vs {away}" + (f" ({label})" if label else "")
        pred = row.get("prediction") or {}
        markets_p = (pred.get("markets") or {}) if pred else {}
        winner = markets_p.get("winner") or {}
        if winner.get("status") == "ok":
            side = str(winner.get("predicted_winner") or "").title()
            winner_cell = (
                f"{side} {float(winner.get('home_win_prob', 0)):.0%}/"
                f"{float(winner.get('away_win_prob', 0)):.0%} "
                f"(margin {winner.get('predicted_margin')})"
            )
        else:
            winner_cell = winner.get("status") or "pending"
        result = row.get("result") or {}
        if result.get("status") == "final":
            result_cell = (
                f"{result.get('winner')} "
                f"{result.get('home_score')}-{result.get('away_score')}"
            )
        else:
            result_cell = result.get("status") or "—"
        top_cell = format_player_market_cell(
            markets_p.get("top_runs"),
            result.get("top_runs") if result.get("status") == "final" else None,
            kind="top_runs",
            score=row.get("score_top_runs"),
        )
        econ_cell = format_player_market_cell(
            markets_p.get("most_economical"),
            result.get("most_economical") if result.get("status") == "final" else None,
            kind="most_economical",
            score=row.get("score_most_economical"),
        )
        lines.append(
            f"| {row.get('match_number') or ''} | {match_name} | {row.get('venue') or 'TBA'} | "
            f"{row.get('first_ball_utc')} | {winner_cell} | {top_cell} | {econ_cell} | {result_cell} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_scoreboard_html(board: dict[str, Any]) -> str:
    # Embed JSON so file:// opens without a local server (browsers block fetch of local JSON).
    template_path = DOCS_DIR / "scoreboard.template.html"
    if not template_path.exists():
        raise FatalError(f"Missing scoreboard template: {template_path}")
    template = template_path.read_text(encoding="utf-8")
    payload = json.dumps(board, ensure_ascii=False).replace("</", "<\\/")
    return template.replace("__SCOREBOARD_JSON__", payload)


def write_docs(board: dict[str, Any]) -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(SCOREBOARD_JSON, board)
    SCOREBOARD_MD.write_text(render_scoreboard_md(board), encoding="utf-8")
    (DOCS_DIR / "index.html").write_text(render_scoreboard_html(board), encoding="utf-8")


def inside_season_window(now: datetime) -> bool:
    return SEASON_START <= now <= SEASON_END


def run_pipeline(*, docs_only: bool = False) -> int:
    fixtures_doc = load_fixtures_doc()
    fixtures = fixtures_doc["fixtures"]
    now = utc_now()
    print(f"[run] now={iso_z(now)} lookahead={LOOKAHEAD_HOURS}h docs_only={docs_only}", flush=True)

    if docs_only:
        board = build_scoreboard(fixtures)
        write_docs(board)
        print("[run] docs refreshed", flush=True)
        return 0

    finals_filled = resolve_finals(fixtures_doc, now)
    fixtures = fixtures_doc["fixtures"]

    due_for_predict = [
        fx
        for fx in fixtures
        if fixture_predictable(fx)
        and now < parse_utc(fx["first_ball_utc"])
        and now + timedelta(hours=LOOKAHEAD_HOURS) >= parse_utc(fx["first_ball_utc"])
    ]
    needing_write = []
    for fx in due_for_predict:
        first_ball = parse_utc(fx["first_ball_utc"])
        doc = load_prediction_doc(fx["match_id"])
        xi_window = in_xi_lock_window(first_ball, now)
        # Outside the XI window, use the version-gap rule. Inside it, predict_match
        # decides after the live XI scrape (TBA waits must not trip the progress assert).
        if xi_window:
            if not has_xi_locked_version(doc):
                needing_write.append(fx)
        elif should_write_new_version(doc, first_ball, now):
            needing_write.append(fx)

    written = 0
    xi_waiting = 0
    for fx in needing_write:
        first_ball = parse_utc(fx["first_ball_utc"])
        before_xi = has_xi_locked_version(load_prediction_doc(fx["match_id"]))
        if predict_match(fx, now):
            written += 1
        elif in_xi_lock_window(first_ball, now) and not before_xi:
            xi_waiting += 1

    written += hold_for_xi_locks(fixtures)
    now = utc_now()

    # Progress assert: only fail when a required write still did not land.
    # Waiting on unpublished toss XI is expected and must not fail the job.
    still_required = []
    xi_waiting = 0
    due_for_predict = [
        fx
        for fx in fixtures
        if fixture_predictable(fx)
        and now < parse_utc(fx["first_ball_utc"])
        and now + timedelta(hours=LOOKAHEAD_HOURS) >= parse_utc(fx["first_ball_utc"])
    ]
    for fx in due_for_predict:
        first_ball = parse_utc(fx["first_ball_utc"])
        doc = load_prediction_doc(fx["match_id"])
        if in_xi_lock_window(first_ball, now):
            if has_xi_locked_version(doc):
                continue
            xi_waiting += 1
            if not doc.get("versions"):
                still_required.append(fx)
            continue
        if should_write_new_version(doc, first_ball, now):
            still_required.append(fx)

    for fx in fixtures:
        mark_missed_markets(fx, now)

    result_writes = 0
    due_results = [
        fx
        for fx in fixtures
        if fixture_predictable(fx)
        and now >= parse_utc(fx["first_ball_utc"]) + timedelta(hours=3)
        and not ((load_result(fx["match_id"]) or {}).get("locked"))
    ]
    for fx in due_results:
        if fetch_result_for_match(fx, now):
            result_writes += 1

    board = build_scoreboard(fixtures)
    write_docs(board)

    if inside_season_window(now):
        if still_required and written == 0:
            raise FatalError(
                "Progress assertion failed: matches due in lookahead needed predictions "
                f"but wrote zero versions ({[f['match_id'] for f in still_required]})"
            )
        stale_unscored = []
        for fx in fixtures:
            if not fixture_predictable(fx):
                continue
            first_ball = parse_utc(fx["first_ball_utc"])
            if now < first_ball + timedelta(hours=RESULT_LOCK_HOURS):
                continue
            result = load_result(fx["match_id"])
            if not result or result.get("status") != "final":
                # If we attempted lookups this run, result_writes>0 is enough for those due.
                if fx in due_results and result_writes == 0:
                    stale_unscored.append(fx["match_id"])
        if stale_unscored:
            raise FatalError(
                "Progress assertion failed: finished matches still unscored and no successful "
                f"result write this run: {stale_unscored}"
            )

    print(
        f"[run] complete finals_filled={finals_filled} "
        f"predictions_written={written} xi_waiting={xi_waiting} "
        f"result_writes={result_writes}",
        flush=True,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BBL Predictor runner")
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="Rebuild SCOREBOARD.md and docs/ from disk without calling Gemini",
    )
    args = parser.parse_args(argv)
    try:
        return run_pipeline(docs_only=args.docs_only)
    except FatalError as exc:
        print(f"FATAL: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"FATAL: unexpected error: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
