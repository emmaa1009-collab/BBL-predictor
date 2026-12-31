"""Aggregate BBL|16 player form from completed ESPN scorecards."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from espn_results import (
    EspnLookupError,
    fetch_summary,
    find_event_id,
    normalize_team,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES_PATH = ROOT / "data" / "fixtures.json"
RESULTS_DIR = ROOT / "data" / "results"
CACHE_DIR = ROOT / "data" / "cache" / "season_form"

_ADDITIVE = (
    "runs",
    "ballsFaced",
    "batted",
    "balls",
    "overs",
    "conceded",
    "wickets",
    "inningsBowled",
)


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def cricket_overs_to_balls(overs: float) -> int:
    """Convert cricket notation (3.4 = 3 overs + 4 balls) to balls."""
    whole = int(overs)
    frac = int(round((float(overs) - whole) * 10))
    if frac >= 6:
        whole += frac // 6
        frac = frac % 6
    return whole * 6 + max(0, frac)


def balls_to_cricket_overs(balls: float) -> float:
    total = int(round(balls))
    return (total // 6) + (total % 6) / 10.0


def _ingest_statistics(stat_block: dict[str, Any] | None, out: dict[str, float]) -> None:
    if not isinstance(stat_block, dict):
        return
    for cat in stat_block.get("categories") or []:
        for st in cat.get("stats") or []:
            name = st.get("name")
            if name not in _ADDITIVE:
                continue
            try:
                val = float(st.get("value") or 0)
            except (TypeError, ValueError):
                continue
            out[name] = out.get(name, 0.0) + val


def period_category_stats(period: dict[str, Any]) -> dict[str, float]:
    """Read one innings block. Prefer period.statistics so nested copies are not doubled."""
    out: dict[str, float] = {}
    if period.get("statistics"):
        _ingest_statistics(period.get("statistics"), out)
        return out
    for linescore in period.get("linescores") or []:
        _ingest_statistics(linescore.get("statistics"), out)
    return out


def roster_player_stats(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract per-player batting/bowling totals from an ESPN summary payload."""
    rows: list[dict[str, Any]] = []
    for block in summary.get("rosters") or []:
        team = (block.get("team") or {}).get("displayName") or ""
        for row in block.get("roster") or []:
            ath = row.get("athlete") or {}
            name = (ath.get("displayName") or ath.get("fullName") or ath.get("name") or "").strip()
            if not name:
                continue
            merged: dict[str, float] = {}
            for period in row.get("linescores") or []:
                if not isinstance(period, dict):
                    continue
                for key, val in period_category_stats(period).items():
                    merged[key] = merged.get(key, 0.0) + val
            bowl_balls = merged.get("balls", 0.0)
            if not bowl_balls and merged.get("overs"):
                bowl_balls = float(cricket_overs_to_balls(merged["overs"]))
            rows.append(
                {
                    "name": name,
                    "team": team,
                    "runs": merged.get("runs", 0.0),
                    "balls_faced": merged.get("ballsFaced", 0.0),
                    "innings_batted": 1.0 if merged.get("batted", 0) or merged.get("runs", 0) else 0.0,
                    "bowl_balls": bowl_balls,
                    "conceded": merged.get("conceded", 0.0),
                    "wickets": merged.get("wickets", 0.0),
                    "innings_bowled": 1.0
                    if merged.get("inningsBowled", 0) or bowl_balls
                    else 0.0,
                }
            )
    return rows


def aggregate_form(match_rows: list[list[dict[str, Any]]]) -> dict[str, dict[str, float]]:
    totals: dict[str, dict[str, float]] = {}
    for rows in match_rows:
        seen: set[str] = set()
        for row in rows:
            key = normalize_team(row["name"])
            if not key or key in seen:
                continue
            seen.add(key)
            bucket = totals.setdefault(
                key,
                {
                    "name": row["name"],
                    "matches": 0.0,
                    "runs": 0.0,
                    "balls_faced": 0.0,
                    "bat_inns": 0.0,
                    "bowl_balls": 0.0,
                    "conceded": 0.0,
                    "wickets": 0.0,
                    "bowl_inns": 0.0,
                },
            )
            bucket["matches"] += 1
            bucket["runs"] += float(row.get("runs") or 0)
            bucket["balls_faced"] += float(row.get("balls_faced") or 0)
            bucket["bat_inns"] += float(row.get("innings_batted") or 0)
            bucket["bowl_balls"] += float(row.get("bowl_balls") or 0)
            bucket["conceded"] += float(row.get("conceded") or 0)
            bucket["wickets"] += float(row.get("wickets") or 0)
            bucket["bowl_inns"] += float(row.get("innings_bowled") or 0)
            bucket["name"] = row["name"]
    return totals


def _surname(name: str) -> str:
    parts = normalize_team(name).split()
    return parts[-1] if parts else ""


def lookup_form(form: dict[str, dict[str, float]], name: str) -> dict[str, float] | None:
    key = normalize_team(name)
    if key in form:
        return form[key]
    sur = _surname(name)
    hits = [row for k, row in form.items() if _surname(k) == sur]
    if len(hits) == 1:
        return hits[0]
    return None


def format_player_form(row: dict[str, float] | None) -> str:
    if not row:
        return "no BBL|16 stats yet"
    bits = [f"{int(row.get('matches') or 0)} mat"]
    bat_inns = float(row.get("bat_inns") or 0)
    if bat_inns:
        runs = float(row.get("runs") or 0)
        balls = float(row.get("balls_faced") or 0)
        avg = runs / bat_inns
        sr = (100.0 * runs / balls) if balls else 0.0
        bits.append(f"bat {int(runs)} r @ {avg:.1f} avg, SR {sr:.0f}")
    bowl_inns = float(row.get("bowl_inns") or 0)
    bowl_balls = float(row.get("bowl_balls") or 0)
    if bowl_inns or bowl_balls:
        conceded = float(row.get("conceded") or 0)
        wickets = float(row.get("wickets") or 0)
        overs = balls_to_cricket_overs(bowl_balls)
        true_overs = bowl_balls / 6.0 if bowl_balls else 0.0
        econ = (conceded / true_overs) if true_overs else 0.0
        bits.append(f"bowl {overs:.1f} ov, {int(wickets)} wkts, econ {econ:.2f}")
    return "; ".join(bits)


def load_completed_fixtures(
    *, before_utc: str, exclude_match_id: str | None = None
) -> list[dict[str, Any]]:
    if not FIXTURES_PATH.exists():
        return []
    fixtures = json.loads(FIXTURES_PATH.read_text(encoding="utf-8")).get("fixtures") or []
    cutoff = parse_utc(before_utc)
    out: list[dict[str, Any]] = []
    for fx in fixtures:
        if exclude_match_id and fx.get("match_id") == exclude_match_id:
            continue
        first = fx.get("first_ball_utc")
        if not first or parse_utc(str(first)) >= cutoff:
            continue
        result_path = RESULTS_DIR / f"{fx['match_id']}.json"
        if not result_path.exists():
            continue
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if result.get("status") != "final":
            continue
        out.append(fx)
    return out


def _cache_path(match_id: str) -> Path:
    return CACHE_DIR / f"{match_id}.json"


def _load_cached_rows(match_id: str) -> list[dict[str, Any]] | None:
    path = _cache_path(match_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = payload.get("rows")
    return rows if isinstance(rows, list) and rows else None


def _save_cached_rows(match_id: str, rows: list[dict[str, Any]], source: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(match_id).write_text(
        json.dumps({"match_id": match_id, "source": source, "rows": rows}, indent=2) + "\n",
        encoding="utf-8",
    )


def gather_season_form(
    *,
    before_utc: str,
    exclude_match_id: str | None = None,
) -> dict[str, Any]:
    """Fetch completed-match ESPN summaries and aggregate player form."""
    gaps: list[str] = []
    sources: list[str] = []
    match_rows: list[list[dict[str, Any]]] = []
    completed = load_completed_fixtures(before_utc=before_utc, exclude_match_id=exclude_match_id)
    for fx in completed:
        match_id = str(fx.get("match_id") or "")
        home = str(fx.get("home") or "")
        away = str(fx.get("away") or "")
        first = str(fx.get("first_ball_utc") or "")
        if not match_id or not home or not away or not first:
            continue
        cached = _load_cached_rows(match_id)
        if cached:
            match_rows.append(cached)
            sources.append(f"cache:season_form/{match_id}")
            continue
        try:
            event_id = find_event_id(home, away, first)
            summary = fetch_summary(event_id)
            rows = roster_player_stats(summary)
            source = (
                "https://site.api.espn.com/apis/site/v2/sports/cricket/8044/summary"
                f"?event={event_id}"
            )
            if rows:
                match_rows.append(rows)
                sources.append(source)
                _save_cached_rows(match_id, rows, source)
            else:
                gaps.append(f"season form empty roster for {match_id}")
        except EspnLookupError as exc:
            gaps.append(f"season form {match_id}: {exc}")
    form = aggregate_form(match_rows)
    return {
        "matches_used": len(match_rows),
        "players": form,
        "sources": sources,
        "gaps": gaps,
    }


def format_season_form_for_squads(
    form_payload: dict[str, Any],
    squads: dict[str, list[dict[str, str]]],
) -> str:
    form = form_payload.get("players") or {}
    lines = [
        f"BBL|16 season form from {form_payload.get('matches_used') or 0} completed matches "
        "(use this over reputation / famous names):"
    ]
    for team, players in squads.items():
        lines.append(f"  {team}:")
        for p in players:
            name = p.get("name") or ""
            if not name:
                continue
            lines.append(f"    - {name}: {format_player_form(lookup_form(form, name))}")
    return "\n".join(lines)
