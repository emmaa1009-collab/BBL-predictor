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
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
FIXTURES_PATH = DATA / "fixtures.json"
PREDICTIONS_DIR = DATA / "predictions"
RESULTS_DIR = DATA / "results"
BASELINE_ODDS_PATH = DATA / "baseline_odds.json"
SCOREBOARD_MD = ROOT / "SCOREBOARD.md"
DOCS_DIR = ROOT / "docs"
SCOREBOARD_JSON = DOCS_DIR / "scoreboard.json"

SDK_VERSION = "google-genai==2.34.0"
DEFAULT_MODEL = "gemini-2.5-flash"
LOOKAHEAD_HOURS = 12
MIN_VERSION_GAP_HOURS = 3
MIN_OVERS_DEFAULT = 2.0
RESULT_LOCK_HOURS = 24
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


def validate_prediction_version(version: dict[str, Any], fx: dict[str, Any]) -> dict[str, Any]:
    markets = version.get("markets")
    if not isinstance(markets, dict):
        raise FatalError("Prediction missing markets object")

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
            pick = str(market.get("pick", "")).strip()
            if pick not in candidates:
                raise FatalError(f"{key} pick not in candidate set")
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


def build_predict_prompt(fx: dict[str, Any]) -> str:
    return f"""You are forecasting Men's Big Bash League (BBL|16) markets BEFORE the first ball.

Match id: {fx['match_id']}
Home: {fx['home']}
Away: {fx['away']}
Venue: {fx.get('venue')}
First ball (UTC): {fx['first_ball_utc']}
Match number: {fx.get('match_number')}

Research current form, likely XI / 13-player squad, roles, venue/pitch/weather (dew), and head-to-head.
Official XIs are typically locked at the toss (~30–45 minutes before the first ball). Before that, use the announced squad or likely XI and say so in reasoning.

HARD RULES:
- If you can see live or final scorecard stats for THIS match, refuse all markets.
- Do not invent players. Candidate sets must be plausible named players for these sides.
- Prefer refuse over a thin guess.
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


def build_result_prompt(fx: dict[str, Any]) -> str:
    return f"""Look up the FINAL result of this completed Men's BBL match. If still in progress or unavailable, say so.

Match id: {fx['match_id']}
Home: {fx['home']}
Away: {fx['away']}
Venue: {fx.get('venue')}
First ball (UTC): {fx['first_ball_utc']}

Return one JSON object only:
{{
  "status": "final" | "unavailable" | "in_progress",
  "home_score": int,
  "away_score": int,
  "winner": "home" | "away" | "tie" | "no_result",
  "margin": int,
  "top_runs": {{"player": "Name", "runs": int}} or {{"tied_players": ["A","B"], "runs": int}},
  "most_economical": {{
    "player": "Name",
    "economy": number,
    "overs": number
  }} or {{
    "tied_players": ["A","B"],
    "economy": number,
    "overs": number
  }},
  "source": "string",
  "notes": "string"
}}

Most economical must only consider bowlers who bowled at least {MIN_OVERS_DEFAULT} overs.
If you cannot verify a final scorecard, status=unavailable.
"""


def gemini_json(prompt: str, *, label: str) -> dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise FatalError("GEMINI_API_KEY is not set")

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:  # noqa: BLE001
        raise FatalError(f"Failed to import google-genai ({SDK_VERSION}): {exc}") from exc

    client = genai.Client(api_key=api_key)
    model = model_id()
    print(f"[gemini] {label} model={model} sdk={SDK_VERSION}", flush=True)

    try:
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        )
    except Exception as exc:  # noqa: BLE001
        raise FatalError(f"Gemini API call failed ({label}): {exc}") from exc

    text = getattr(response, "text", None)
    if not text:
        # Fall back to candidates content parts.
        try:
            parts = response.candidates[0].content.parts
            text = "".join(getattr(p, "text", "") or "" for p in parts)
        except Exception as exc:  # noqa: BLE001
            raise FatalError(f"Gemini returned empty response ({label}): {exc}") from exc
    if not text or not str(text).strip():
        raise FatalError(f"Gemini returned empty text ({label})")

    try:
        return extract_json_object(str(text))
    except Exception as exc:  # noqa: BLE001
        raise FatalError(f"Gemini schema/parse failure ({label}): {exc}") from exc


def should_write_new_version(doc: dict[str, Any], first_ball: datetime, now: datetime) -> bool:
    if now >= first_ball:
        return False
    versions = doc.get("versions") or []
    if not versions:
        return True
    latest = max(versions, key=lambda v: parse_utc(v["made_at"]))
    age = now - parse_utc(latest["made_at"])
    return age >= timedelta(hours=MIN_VERSION_GAP_HOURS)


def predict_match(fx: dict[str, Any], now: datetime) -> bool:
    """Returns True if a new version was appended."""
    first_ball = parse_utc(fx["first_ball_utc"])
    if now >= first_ball:
        return False
    if now + timedelta(hours=LOOKAHEAD_HOURS) < first_ball:
        return False
    if not fixture_predictable(fx):
        return False

    doc = load_prediction_doc(fx["match_id"])
    if not should_write_new_version(doc, first_ball, now):
        print(f"[predict] skip {fx['match_id']} (recent version exists)", flush=True)
        return False

    raw = gemini_json(build_predict_prompt(fx), label=f"predict:{fx['match_id']}")
    version = {
        "made_at": iso_z(now),
        "model": model_id(),
        "sdk": SDK_VERSION,
        "first_ball_utc": fx["first_ball_utc"],
        "venue": fx.get("venue", ""),
        "conditions_notes": str(raw.get("conditions_notes", "")).strip(),
        "markets": raw.get("markets", {}),
    }
    version = validate_prediction_version(version, fx)
    doc.setdefault("match_id", fx["match_id"])
    doc.setdefault("home", fx.get("home"))
    doc.setdefault("away", fx.get("away"))
    doc.setdefault("versions", [])
    # Append-only: never edit prior versions.
    doc["versions"].append(version)
    save_prediction_doc(doc)
    print(f"[predict] wrote version for {fx['match_id']}", flush=True)
    return True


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
    """Lookup/update result. Returns True if a write was attempted successfully for a due match."""
    first_ball = parse_utc(fx["first_ball_utc"])
    if now < first_ball + timedelta(hours=3):
        return False
    if not fixture_predictable(fx):
        return False

    existing = load_result(fx["match_id"])
    if existing and existing.get("locked"):
        return False

    raw = gemini_json(build_result_prompt(fx), label=f"result:{fx['match_id']}")
    parsed = validate_result_payload(raw, fx)
    if parsed.get("status") != "final":
        print(f"[result] {fx['match_id']} not final ({parsed.get('status')})", flush=True)
        # Still counts as a successful lookup attempt for progress assertion.
        pending = {
            "match_id": fx["match_id"],
            "status": parsed.get("status", "unavailable"),
            "locked": False,
            "looked_up_at": iso_z(now),
            "source": raw.get("source", ""),
            "notes": raw.get("notes", ""),
        }
        if existing and existing.get("status") == "final" and not existing.get("locked"):
            # Keep prior provisional final if new lookup is unavailable.
            return True
        write_json(result_path(fx["match_id"]), pending)
        return True

    lock = False
    if existing and existing.get("status") == "final" and results_agree(existing, parsed):
        lock = True
    if now >= first_ball + timedelta(hours=RESULT_LOCK_HOURS):
        lock = True
    parsed["locked"] = lock
    if existing and existing.get("status") == "final":
        parsed["prior_lookup"] = {
            "home_score": existing.get("home_score"),
            "away_score": existing.get("away_score"),
            "winner": existing.get("winner"),
            "looked_up_at": existing.get("looked_up_at"),
        }
    write_json(result_path(fx["match_id"]), parsed)
    print(f"[result] wrote {fx['match_id']} locked={lock}", flush=True)
    return True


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
        if not fixture_predictable(fx):
            continue
        first_ball = parse_utc(fx["first_ball_utc"])
        pred_doc = load_prediction_doc(fx["match_id"])
        version = latest_pre_first_ball_version(pred_doc, first_ball)
        result = load_result(fx["match_id"])
        row: dict[str, Any] = {
            "match_id": fx["match_id"],
            "match_number": fx.get("match_number"),
            "home": fx.get("home"),
            "away": fx.get("away"),
            "first_ball_utc": fx["first_ball_utc"],
            "venue": fx.get("venue"),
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

        if result and result.get("status") == "final" and version:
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
        "| # | Match | First ball (UTC) | Winner pick | Result | Top runs | Econ |",
        "|---:|---|---|---|---|---|---|",
    ]
    for row in board["matches"]:
        pred = row.get("prediction") or {}
        markets_p = (pred.get("markets") or {}) if pred else {}
        winner = markets_p.get("winner") or {}
        if winner.get("status") == "ok":
            winner_cell = (
                f"{winner.get('predicted_winner')} "
                f"({winner.get('home_win_prob'):.2f}/{winner.get('away_win_prob'):.2f})"
            )
        else:
            winner_cell = winner.get("status") or "—"
        result = row.get("result") or {}
        if result.get("status") == "final":
            result_cell = (
                f"{result.get('winner')} "
                f"{result.get('home_score')}-{result.get('away_score')}"
            )
        else:
            result_cell = result.get("status") or "—"
        top = markets_p.get("top_runs") or {}
        econ = markets_p.get("most_economical") or {}
        top_cell = top.get("pick") if top.get("status") == "ok" else (top.get("status") or "—")
        econ_cell = econ.get("pick") if econ.get("status") == "ok" else (econ.get("status") or "—")
        lines.append(
            f"| {row.get('match_number') or ''} | {row.get('home')} vs {row.get('away')} | "
            f"{row.get('first_ball_utc')} | {winner_cell} | {result_cell} | {top_cell} | {econ_cell} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_docs(board: dict[str, Any]) -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(SCOREBOARD_JSON, board)
    SCOREBOARD_MD.write_text(render_scoreboard_md(board), encoding="utf-8")
    index = DOCS_DIR / "index.html"
    if not index.exists():
        index.write_text(DEFAULT_INDEX_HTML, encoding="utf-8")


DEFAULT_INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>BBL Predictor Scoreboard</title>
  <style>
    :root {
      --bg: #0f1714;
      --panel: #18211d;
      --ink: #e8f0ea;
      --muted: #9bb0a3;
      --accent: #3ddc97;
      --line: #2a3a32;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "IBM Plex Sans", "Segoe UI", sans-serif;
      background:
        radial-gradient(1200px 500px at 10% -10%, #1d3b2f 0%, transparent 55%),
        radial-gradient(900px 400px at 100% 0%, #243528 0%, transparent 50%),
        var(--bg);
      color: var(--ink);
      min-height: 100vh;
    }
    main { width: min(1100px, calc(100% - 2rem)); margin: 0 auto; padding: 2.5rem 0 4rem; }
    h1 { font-family: "IBM Plex Serif", Georgia, serif; font-weight: 600; font-size: clamp(2rem, 4vw, 3rem); margin: 0 0 0.4rem; }
    .sub { color: var(--muted); margin-bottom: 2rem; }
    .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 1rem; margin-bottom: 2rem; }
    @media (max-width: 800px) { .grid { grid-template-columns: 1fr; } }
    .stat {
      background: color-mix(in srgb, var(--panel) 88%, black);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 1rem 1.1rem;
    }
    .stat h2 { margin: 0 0 0.6rem; font-size: 0.95rem; color: var(--accent); letter-spacing: 0.02em; }
    .stat dl { display: grid; grid-template-columns: auto 1fr; gap: 0.25rem 0.8rem; margin: 0; }
    .stat dt { color: var(--muted); }
    .stat dd { margin: 0; text-align: right; font-variant-numeric: tabular-nums; }
    table { width: 100%; border-collapse: collapse; font-size: 0.92rem; }
    th, td { padding: 0.65rem 0.5rem; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    .empty { color: var(--muted); }
  </style>
</head>
<body>
  <main>
    <h1>BBL Predictor</h1>
    <p class="sub" id="generated">Loading scoreboard…</p>
    <section class="grid" id="summary"></section>
    <table>
      <thead>
        <tr>
          <th>#</th>
          <th>Match</th>
          <th>Winner</th>
          <th>Result</th>
          <th>Top runs</th>
          <th>Econ</th>
        </tr>
      </thead>
      <tbody id="rows"></tbody>
    </table>
  </main>
  <script>
    const pct = (v) => v == null ? "—" : `${(v * 100).toFixed(1)}%`;
    const num = (v, d = 3) => v == null ? "—" : Number(v).toFixed(d);
    fetch("./scoreboard.json")
      .then((r) => r.json())
      .then((board) => {
        document.getElementById("generated").textContent =
          `Generated ${board.generated_at} · markets scored separately · latest pre-first-ball version only`;
        const summary = document.getElementById("summary");
        const order = [
          ["winner", "Match winner"],
          ["top_runs", "Top run scorer"],
          ["most_economical", "Most economical"],
        ];
        summary.innerHTML = order.map(([key, label]) => {
          const m = board.markets[key];
          return `<article class="stat"><h2>${label}</h2><dl>
            <dt>n</dt><dd>${m.n}</dd>
            <dt>Hit rate</dt><dd>${pct(m.hit_rate)}</dd>
            <dt>Brier</dt><dd>${num(m.brier)}</dd>
            <dt>Missed</dt><dd>${m.missed}</dd>
          </dl></article>`;
        }).join("");
        const rows = document.getElementById("rows");
        rows.innerHTML = board.matches.map((row) => {
          const markets = row.prediction?.markets || {};
          const winner = markets.winner || {};
          const winnerText = winner.status === "ok"
            ? `${winner.predicted_winner} (${Number(winner.home_win_prob).toFixed(2)}/${Number(winner.away_win_prob).toFixed(2)})`
            : (winner.status || "—");
          const result = row.result || {};
          const resultText = result.status === "final"
            ? `${result.winner} ${result.home_score}-${result.away_score}`
            : (result.status || "—");
          const top = markets.top_runs || {};
          const econ = markets.most_economical || {};
          return `<tr>
            <td>${row.match_number ?? ""}</td>
            <td>${row.home ?? "TBA"} vs ${row.away ?? "TBA"}</td>
            <td>${winnerText}</td>
            <td>${resultText}</td>
            <td>${top.status === "ok" ? top.pick : (top.status || "—")}</td>
            <td>${econ.status === "ok" ? econ.pick : (econ.status || "—")}</td>
          </tr>`;
        }).join("") || `<tr><td colspan="6" class="empty">No matches yet.</td></tr>`;
      })
      .catch((err) => {
        document.getElementById("generated").textContent = `Failed to load scoreboard.json (${err})`;
      });
  </script>
</body>
</html>
"""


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
    needing_first_version = []
    for fx in due_for_predict:
        doc = load_prediction_doc(fx["match_id"])
        if should_write_new_version(doc, parse_utc(fx["first_ball_utc"]), now):
            needing_first_version.append(fx)

    written = 0
    for fx in needing_first_version:
        if predict_match(fx, now):
            written += 1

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
        if needing_first_version and written == 0:
            raise FatalError(
                "Progress assertion failed: matches due in lookahead needed predictions "
                f"but wrote zero versions ({[f['match_id'] for f in needing_first_version]})"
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
        f"predictions_written={written} result_writes={result_writes}",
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
