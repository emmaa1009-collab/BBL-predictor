"""Fetch BBL results from ESPN public APIs / scorecard HTML (no Gemini Search)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

ESPN_LEAGUE_ID = "8044"
USER_AGENT = "BBL-predictor/1.0 (+https://github.com/emmaa1009-collab/BBL-predictor)"
MIN_OVERS_DEFAULT = 2.0

BOWLING_ROW_RE = re.compile(
    r'title="View the player profile of ([^"]+)"[^>]*>[^<]{0,80}</a>\s*</td>\s*'
    r'<td class="highlight mobile active"[^>]*>\s*</td>\s*'
    r'<td[^>]*>\s*([0-9]+(?:\.[0-9]+)?)\s*</td>\s*'
    r'<td[^>]*>\s*(\d+)\s*</td>\s*'
    r'<td[^>]*>\s*(\d+)\s*</td>\s*'
    r'<td[^>]*>\s*(\d+)\s*</td>\s*'
    r'<td[^>]*>\s*([0-9]+(?:\.[0-9]+)?)\s*</td>',
    re.S,
)
WON_BY_WICKETS_RE = re.compile(r"won by\s+(\d+)\s+wkt", re.I)
WON_BY_RUNS_RE = re.compile(r"won by\s+(\d+)\s+run", re.I)


class EspnLookupError(Exception):
    """Recoverable ESPN lookup failure (treat as unavailable, not fatal)."""


def http_get_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise EspnLookupError(f"HTTP {exc.code} for {url}") from exc
    except Exception as exc:  # noqa: BLE001
        raise EspnLookupError(f"Request failed for {url}: {exc}") from exc


def http_get_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise EspnLookupError(f"HTTP {exc.code} for {url}") from exc
    except Exception as exc:  # noqa: BLE001
        raise EspnLookupError(f"Request failed for {url}: {exc}") from exc


def date_key(first_ball_utc: str) -> str:
    dt = datetime.fromisoformat(first_ball_utc.replace("Z", "+00:00"))
    return dt.strftime("%Y%m%d")


def normalize_team(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def find_event_id(home: str, away: str, first_ball_utc: str) -> str:
    key = date_key(first_ball_utc)
    url = (
        f"https://site.api.espn.com/apis/site/v2/sports/cricket/"
        f"{ESPN_LEAGUE_ID}/scoreboard?dates={key}"
    )
    data = http_get_json(url)
    home_n = normalize_team(home)
    away_n = normalize_team(away)
    for event in data.get("events") or []:
        comps = event.get("competitions") or []
        if not comps:
            continue
        teams = {
            normalize_team(c.get("team", {}).get("displayName") or c.get("team", {}).get("name") or ""): c.get(
                "homeAway"
            )
            for c in comps[0].get("competitors") or []
        }
        if home_n in teams and away_n in teams:
            return str(event["id"])
    raise EspnLookupError(f"No ESPN event for {home} vs {away} on {key}")


def fetch_summary(event_id: str) -> dict[str, Any]:
    url = (
        f"https://site.api.espn.com/apis/site/v2/sports/cricket/"
        f"{ESPN_LEAGUE_ID}/summary?event={urllib.parse.quote(event_id)}"
    )
    return http_get_json(url)


def scorecard_html_url(event_id: str) -> str:
    return f"https://www.espn.com/cricket/series/{ESPN_LEAGUE_ID}/scorecard/{event_id}"


def parse_overs(value: str | float | int) -> float:
    text = str(value).strip()
    if "." in text:
        whole, balls = text.split(".", 1)
        return int(whole) + int(balls) / 10.0
    return float(text)


def parse_bowling_from_html(html: str, *, min_overs: float = MIN_OVERS_DEFAULT) -> list[dict[str, Any]]:
    bowlers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, overs_s, _maidens, runs_s, wickets_s, econ_s in BOWLING_ROW_RE.findall(html):
        if name in seen:
            continue
        seen.add(name)
        overs = parse_overs(overs_s)
        if overs < min_overs:
            continue
        bowlers.append(
            {
                "player": name,
                "overs": overs,
                "runs": int(runs_s),
                "wickets": int(wickets_s),
                "economy": float(econ_s),
            }
        )
    return bowlers


def top_runs_from_leaders(summary: dict[str, Any]) -> dict[str, Any]:
    best_runs = -1
    players: list[str] = []
    for team_block in summary.get("leaders") or []:
        for linescore in team_block.get("linescores") or []:
            for category in linescore.get("leaders") or []:
                if (category.get("name") or "").lower() != "runs":
                    continue
                for entry in category.get("leaders") or []:
                    try:
                        runs = int(float(entry.get("value") or entry.get("displayValue") or 0))
                    except (TypeError, ValueError):
                        continue
                    athlete = entry.get("athlete") or {}
                    name = (athlete.get("displayName") or athlete.get("name") or "").strip()
                    if not name:
                        continue
                    if runs > best_runs:
                        best_runs = runs
                        players = [name]
                    elif runs == best_runs and name not in players:
                        players.append(name)
    if best_runs < 0 or not players:
        raise EspnLookupError("Could not determine top run scorer from ESPN leaders")
    if len(players) == 1:
        return {"player": players[0], "runs": best_runs}
    return {"tied_players": players, "runs": best_runs}


def most_economical_from_bowlers(bowlers: list[dict[str, Any]]) -> dict[str, Any]:
    if not bowlers:
        raise EspnLookupError("No eligible bowling figures found on ESPN scorecard")
    best = min(b["economy"] for b in bowlers)
    tied = [b for b in bowlers if abs(b["economy"] - best) < 1e-9]
    if len(tied) == 1:
        b = tied[0]
        return {"player": b["player"], "economy": b["economy"], "overs": b["overs"]}
    return {
        "tied_players": [b["player"] for b in tied],
        "economy": best,
        "overs": min(b["overs"] for b in tied),
    }


def parse_margin(summary_text: str, home_score: int, away_score: int) -> int:
    m = WON_BY_WICKETS_RE.search(summary_text or "")
    if m:
        return int(m.group(1))
    m = WON_BY_RUNS_RE.search(summary_text or "")
    if m:
        return int(m.group(1))
    return abs(home_score - away_score)


def parse_final_from_summary(
    summary: dict[str, Any],
    *,
    home: str,
    away: str,
    scorecard_html: str | None = None,
    min_overs: float = MIN_OVERS_DEFAULT,
) -> dict[str, Any]:
    comps = (summary.get("header") or {}).get("competitions") or []
    if not comps:
        raise EspnLookupError("ESPN summary missing competitions")
    comp = comps[0]
    status = (comp.get("status") or {}).get("type") or {}
    state = (status.get("state") or "").lower()
    detail = (status.get("detail") or status.get("description") or "").lower()
    if state not in {"post"} and "final" not in detail and "result" not in detail:
        if state in {"pre", "in"}:
            return {"status": "in_progress"}
        return {"status": "unavailable"}

    home_n = normalize_team(home)
    away_n = normalize_team(away)
    home_score = away_score = None
    winner = None
    for c in comp.get("competitors") or []:
        team_name = normalize_team(c.get("team", {}).get("displayName") or "")
        runs = None
        for ls in c.get("linescores") or []:
            if ls.get("runs") is not None and int(ls.get("runs") or 0) > 0:
                runs = int(ls["runs"])
                break
        if runs is None:
            score_text = str(c.get("score") or "")
            m = re.match(r"(\d+)", score_text)
            if m:
                runs = int(m.group(1))
        if team_name == home_n:
            home_score = runs
            if str(c.get("winner")).lower() == "true":
                winner = "home"
        elif team_name == away_n:
            away_score = runs
            if str(c.get("winner")).lower() == "true":
                winner = "away"

    if home_score is None or away_score is None:
        raise EspnLookupError("Could not parse team totals from ESPN summary")
    if winner is None:
        if home_score == away_score:
            winner = "tie"
        else:
            winner = "home" if home_score > away_score else "away"

    summary_text = (comp.get("status") or {}).get("summary") or ""
    html = scorecard_html
    if html is None:
        event_id = str((summary.get("header") or {}).get("id") or "")
        if not event_id:
            raise EspnLookupError("Missing ESPN event id for scorecard HTML")
        html = http_get_text(scorecard_html_url(event_id))

    bowlers = parse_bowling_from_html(html, min_overs=min_overs)
    return {
        "status": "final",
        "home_score": home_score,
        "away_score": away_score,
        "winner": winner,
        "margin": parse_margin(summary_text, home_score, away_score),
        "top_runs": top_runs_from_leaders(summary),
        "most_economical": most_economical_from_bowlers(bowlers),
        "source": scorecard_html_url(str((summary.get("header") or {}).get("id") or "")),
        "notes": summary_text.strip() or "Parsed from ESPN scoreboard/scorecard",
    }


def lookup_match_result(
    *,
    home: str,
    away: str,
    first_ball_utc: str,
    min_overs: float = MIN_OVERS_DEFAULT,
) -> dict[str, Any]:
    event_id = find_event_id(home, away, first_ball_utc)
    summary = fetch_summary(event_id)
    html = http_get_text(scorecard_html_url(event_id))
    return parse_final_from_summary(
        summary,
        home=home,
        away=away,
        scorecard_html=html,
        min_overs=min_overs,
    )
