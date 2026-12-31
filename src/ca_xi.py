"""Fetch official toss XIs from cricket.com.au match-centre APIs."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from espn_results import normalize_team

USER_AGENT = "BBL-predictor/1.0 (+https://github.com/emmaa1009-collab/BBL-predictor)"
CA_API_BASE = "https://apiv2.cricket.com.au/web"
BBL16_COMPETITION_ID = 4691
MIN_XI_PLAYERS = 11


class CaXiError(Exception):
    """Recoverable cricket.com.au XI lookup failure."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_get_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Origin": "https://www.cricket.com.au",
            "Referer": "https://www.cricket.com.au/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CaXiError(f"HTTP {exc.code} for {url}") from exc
    except Exception as exc:  # noqa: BLE001
        raise CaXiError(f"Request failed for {url}: {exc}") from exc


def club_name(name: str) -> str:
    """Strip CA gender suffixes so 'Brisbane Heat Men' matches 'Brisbane Heat'."""
    cleaned = re.sub(r"\s+(men|women|mens|womens)\s*$", "", (name or "").strip(), flags=re.I)
    return normalize_team(cleaned)


def list_competition_fixtures(competition_id: int = BBL16_COMPETITION_ID) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode(
        {
            "competitionId": competition_id,
            "jsconfig": "eccn:true",
            "format": "json",
            "limit": 100,
        }
    )
    data = http_get_json(f"{CA_API_BASE}/fixtures?{params}")
    rows = data.get("fixtures") or data.get("Fixtures") or []
    if not isinstance(rows, list) or not rows:
        raise CaXiError(f"No fixtures returned for competition {competition_id}")
    return rows


def fetch_scorecard(fixture_id: int) -> dict[str, Any]:
    params = urllib.parse.urlencode(
        {
            "fixtureId": fixture_id,
            "jsconfig": "eccn:true",
            "format": "json",
        }
    )
    data = http_get_json(f"{CA_API_BASE}/views/scorecard?{params}")
    if not isinstance(data.get("fixture"), dict):
        raise CaXiError(f"Scorecard missing fixture for id={fixture_id}")
    return data


def match_number_from_name(name: str) -> int | None:
    m = re.search(r"\bMatch\s+(\d+)\b", name or "", re.I)
    return int(m.group(1)) if m else None


def resolve_ca_fixture_id(
    *,
    home: str,
    away: str,
    first_ball_utc: str,
    match_number: int | None = None,
    competition_id: int = BBL16_COMPETITION_ID,
) -> int:
    """Map our fixture to a cricket.com.au fixture id."""
    rows = list_competition_fixtures(competition_id)
    candidates: list[dict[str, Any]] = []
    if match_number is not None:
        for row in rows:
            if match_number_from_name(str(row.get("name") or "")) == int(match_number):
                candidates.append(row)
    if not candidates:
        day = first_ball_utc[:10]
        for row in rows:
            start = str(row.get("startDateTime") or row.get("StartDateTime") or "")
            if start.startswith(day):
                candidates.append(row)
    if not candidates:
        raise CaXiError(
            f"No CA fixture candidates for {home} vs {away} "
            f"(match_number={match_number}, day={first_ball_utc[:10]})"
        )

    home_n = club_name(home)
    away_n = club_name(away)
    errors: list[str] = []
    for row in candidates:
        fid = int(row.get("id") or row.get("Id") or 0)
        if not fid:
            continue
        try:
            card = fetch_scorecard(fid)
        except CaXiError as exc:
            errors.append(str(exc))
            continue
        fx = card["fixture"]
        ca_home = club_name((fx.get("homeTeam") or {}).get("name") or "")
        ca_away = club_name((fx.get("awayTeam") or {}).get("name") or "")
        if {ca_home, ca_away} == {home_n, away_n}:
            return fid
        errors.append(f"id={fid} teams={ca_home}/{ca_away}")
    raise CaXiError(
        f"Could not resolve CA fixture for {home} vs {away}; tried={errors[:6]}"
    )


def _player_name(row: dict[str, Any]) -> str:
    return str(row.get("displayName") or row.get("name") or "").strip()


def _role_from_type(player_type: str) -> str:
    t = normalize_team(player_type)
    if "allround" in t:
        return "Allrounder"
    if "bowl" in t:
        return "Bowler"
    if "keep" in t:
        return "Wicket Keeper"
    if "bat" in t:
        return "Batter"
    return player_type or ""


def parse_xi_from_scorecard(card: dict[str, Any]) -> dict[str, Any]:
    """Parse Teams-tab XI from a CA scorecard payload.

    Designated fielders are excluded from the playing XI (they are the BBL
    substitute / DF, not among the 11). Empty player lists mean TBA.
    """
    fx = card.get("fixture") or {}
    home = fx.get("homeTeam") or {}
    away = fx.get("awayTeam") or {}
    home_id = home.get("id")
    away_id = away.get("id")
    players = card.get("players") or []
    if not isinstance(players, list):
        players = []

    def team_block(team: dict[str, Any], team_id: Any) -> dict[str, Any]:
        rows = [p for p in players if p.get("teamId") == team_id]
        xi_rows = [p for p in rows if not p.get("isDesignatedFielder")]
        df_rows = [p for p in rows if p.get("isDesignatedFielder")]
        xi_players = []
        for p in sorted(xi_rows, key=lambda r: int(r.get("order") or 0)):
            name = _player_name(p)
            if not name:
                continue
            xi_players.append(
                {
                    "name": name,
                    "role": _role_from_type(str(p.get("type") or "")),
                    "captain": "yes" if p.get("isCaptain") else "no",
                    "keeper": "yes" if p.get("isWicketKeeper") else "no",
                    "order": int(p.get("order") or 0),
                }
            )
        designated = [_player_name(p) for p in df_rows if _player_name(p)]
        return {
            "team": str(team.get("name") or ""),
            "short_name": str(team.get("shortName") or ""),
            "xi": xi_players,
            "designated_fielders": designated,
            "published": len(xi_players) >= MIN_XI_PLAYERS,
        }

    home_block = team_block(home, home_id)
    away_block = team_block(away, away_id)

    ready = bool(home_block["published"] and away_block["published"])
    status = "ready" if ready else "tba"
    return {
        "status": status,
        "fixture_id": int(fx.get("id") or 0),
        "toss_result": str(fx.get("tossResult") or ""),
        "home": home_block,
        "away": away_block,
        "source": f"{CA_API_BASE}/views/scorecard?fixtureId={fx.get('id')}",
        "gathered_at": iso_z(utc_now()),
    }


def fetch_match_xi(
    *,
    home: str,
    away: str,
    first_ball_utc: str,
    match_number: int | None = None,
    fixture_id: int | None = None,
) -> dict[str, Any]:
    """Return XI payload with status ready|tba."""
    fid = fixture_id
    if not fid:
        fid = resolve_ca_fixture_id(
            home=home,
            away=away,
            first_ball_utc=first_ball_utc,
            match_number=match_number,
        )
    card = fetch_scorecard(int(fid))
    parsed = parse_xi_from_scorecard(card)
    # Relabel teams to our fixture names for pool building.
    parsed["home"]["team"] = home
    parsed["away"]["team"] = away
    parsed["fixture_id"] = int(fid)
    return parsed


def xi_fingerprint(payload: dict[str, Any]) -> str:
    names: list[str] = []
    for side in ("home", "away"):
        block = payload.get(side) or {}
        for p in block.get("xi") or []:
            names.append(str(p.get("name") or "").strip())
        for n in block.get("designated_fielders") or []:
            names.append(f"df:{n}")
    return "|".join(names)


def xi_to_squads(payload: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    for side in ("home", "away"):
        block = payload.get(side) or {}
        team = str(block.get("team") or side)
        rows = []
        for p in block.get("xi") or []:
            rows.append(
                {
                    "name": str(p.get("name") or ""),
                    "role": str(p.get("role") or ""),
                    "captain": str(p.get("captain") or "no"),
                    "keeper": str(p.get("keeper") or "no"),
                }
            )
        out[team] = [r for r in rows if r["name"]]
    return out


def xi_designated_unavailable(payload: dict[str, Any]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for side in ("home", "away"):
        block = payload.get(side) or {}
        for name in block.get("designated_fielders") or []:
            rows.append(
                {
                    "name": str(name),
                    "evidence": "Designated fielder on cricket.com.au Teams tab (not in playing XI)",
                }
            )
    return rows


def pools_from_xi(payload: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Both player markets use the full playing XI (DFs already excluded)."""
    names: list[str] = []
    for side in ("home", "away"):
        for p in (payload.get(side) or {}).get("xi") or []:
            name = str(p.get("name") or "").strip()
            if name:
                names.append(name)
    return list(names), list(names)


def extract_espn_roster_xi(summary: dict[str, Any]) -> dict[str, Any] | None:
    """Fallback: ESPN post-toss/post-start rosters with starter flags."""
    rosters = summary.get("rosters") or []
    if not isinstance(rosters, list) or not rosters:
        return None

    by_side: dict[str, dict[str, Any]] = {}
    extras: list[dict[str, str]] = []
    for block in rosters:
        team = (block.get("team") or {}).get("displayName") or (block.get("team") or {}).get("name")
        if not team:
            continue
        ha = str(block.get("homeAway") or "").lower() or f"team:{team}"
        xi_rows: list[dict[str, str]] = []
        df_names: list[str] = []
        for row in block.get("roster") or []:
            ath = row.get("athlete") or {}
            name = ath.get("displayName") or ath.get("fullName") or ath.get("name") or ""
            if not name:
                continue
            role = ((row.get("position") or {}).get("name") or "")
            starter = bool(row.get("starter"))
            active = row.get("active")
            if starter or active is True:
                xi_rows.append(
                    {
                        "name": name,
                        "role": role,
                        "captain": "yes" if row.get("captain") else "no",
                        "keeper": "yes" if "keep" in normalize_team(role) else "no",
                    }
                )
            elif active is False:
                df_names.append(name)
                extras.append(
                    {
                        "name": name,
                        "evidence": "ESPN roster non-starter / inactive (likely designated fielder)",
                    }
                )
        by_side[ha] = {"team": team, "xi": xi_rows, "designated_fielders": df_names}

    home_block = by_side.get("home")
    away_block = by_side.get("away")
    if not home_block or not away_block:
        unnamed = [v for k, v in by_side.items() if not k.startswith("home") and not k.startswith("away")]
        if not home_block and unnamed:
            home_block = unnamed[0]
        if not away_block and len(unnamed) > 1:
            away_block = unnamed[1]
    if not home_block or not away_block:
        return None
    if len(home_block["xi"]) < MIN_XI_PLAYERS or len(away_block["xi"]) < MIN_XI_PLAYERS:
        return None
    return {
        "status": "ready",
        "fixture_id": None,
        "toss_result": "",
        "home": {
            "team": home_block["team"],
            "short_name": "",
            "xi": home_block["xi"],
            "designated_fielders": home_block["designated_fielders"],
            "published": True,
        },
        "away": {
            "team": away_block["team"],
            "short_name": "",
            "xi": away_block["xi"],
            "designated_fielders": away_block["designated_fielders"],
            "published": True,
        },
        "source": "espn:rosters",
        "gathered_at": iso_z(utc_now()),
        "unavailable_extra": extras,
    }


def apply_xi_lock(
    research: dict[str, Any],
    xi: dict[str, Any],
    *,
    home: str,
    away: str,
) -> dict[str, Any]:
    """Rebuild squads/pools from an official XI and mark the research xi_locked."""
    from research_context import format_context_text

    # Ensure team labels match our fixture names.
    xi = {
        **xi,
        "home": {**(xi.get("home") or {}), "team": home},
        "away": {**(xi.get("away") or {}), "team": away},
    }
    squads = xi_to_squads(xi)
    unavailable = xi_designated_unavailable(xi)
    for row in xi.get("unavailable_extra") or []:
        if row not in unavailable:
            unavailable.append(row)
    bat_pool, bowl_pool = pools_from_xi(xi)
    research = dict(research)
    research["squads"] = squads
    research["unavailable_players"] = unavailable
    research["batting_pool"] = bat_pool
    research["bowling_pool"] = bowl_pool
    research["xi_locked"] = True
    research["xi_status"] = "ready"
    research["xi_source"] = xi.get("source")
    research["ca_fixture_id"] = xi.get("fixture_id")
    research["xi_fingerprint"] = xi_fingerprint(xi)
    research["xi_toss_result"] = xi.get("toss_result") or ""
    research["xi"] = {
        "home": [p.get("name") for p in (xi.get("home") or {}).get("xi") or []],
        "away": [p.get("name") for p in (xi.get("away") or {}).get("xi") or []],
        "designated_fielders": {
            home: (xi.get("home") or {}).get("designated_fielders") or [],
            away: (xi.get("away") or {}).get("designated_fielders") or [],
        },
    }
    sources = list(research.get("sources") or [])
    src = str(xi.get("source") or "")
    if src and src not in sources:
        sources.append(src)
    research["sources"] = sources
    gaps = [g for g in (research.get("gaps") or []) if "XI" not in str(g) and "xi" not in str(g)]
    research["gaps"] = gaps
    form = research.get("season_form") or {}
    if form.get("players") is not None:
        from season_form import format_season_form_for_squads

        research["season_form_text"] = format_season_form_for_squads(
            {
                "matches_used": form.get("matches_used") or 0,
                "players": form.get("players") or {},
            },
            squads,
        )
    research["context_text"] = format_context_text(research)
    return research


# Re-export for type checkers / callers that already import EspnLookupError nearby.
__all__ = [
    "BBL16_COMPETITION_ID",
    "CaXiError",
    "apply_xi_lock",
    "extract_espn_roster_xi",
    "fetch_match_xi",
    "parse_xi_from_scorecard",
    "pools_from_xi",
    "resolve_ca_fixture_id",
    "xi_fingerprint",
]
