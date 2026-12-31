"""Gather free public research context for predictions (no Gemini Search)."""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from espn_results import (
    ESPN_LEAGUE_ID,
    EspnLookupError,
    fetch_summary,
    find_event_id,
    http_get_json,
    normalize_team,
)

# Fallback lat/lon when Open-Meteo geocoding misses a venue string.
VENUE_COORDS: dict[str, tuple[float, float]] = {
    "the gabba": (-27.4858, 153.0381),
    "brisbane cricket ground": (-27.4858, 153.0381),
    "woolloongabba": (-27.4858, 153.0381),
    "mcg": (-37.8200, 144.9834),
    "melbourne cricket ground": (-37.8200, 144.9834),
    "scg": (-33.8915, 151.2247),
    "sydney cricket ground": (-33.8915, 151.2247),
    "engie stadium": (-33.8473, 151.0634),
    "adelaide oval": (-34.9156, 138.5962),
    "optus stadium": (-31.9505, 115.8890),
    "ninja stadium": (-42.8777, 147.3257),
    "blundstone arena": (-42.8777, 147.3257),
    "junction oval": (-37.8550, 144.9800),
    "manuka": (-35.3180, 149.1330),
    "corroboree": (-35.3180, 149.1330),
    "launceston": (-41.4250, 147.1360),
    "university of tasmania": (-41.4250, 147.1360),
    "chidambaram": (13.0627, 80.2794),
    "chepauk": (13.0627, 80.2794),
    "chennai": (13.0627, 80.2794),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def strip_html(text: str) -> str:
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", text)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def venue_coords(venue: str | None) -> tuple[float, float] | None:
    if not venue:
        return None
    key = venue.lower()
    for needle, coords in VENUE_COORDS.items():
        if needle in key:
            return coords
    # Geocode last comma-separated place token (usually city).
    place = venue.split(",")[-1].strip() or venue
    url = (
        "https://geocoding-api.open-meteo.com/v1/search?"
        + urllib.parse.urlencode({"name": place, "count": 1, "language": "en", "format": "json"})
    )
    try:
        data = http_get_json(url)
    except EspnLookupError:
        return None
    results = data.get("results") or []
    if not results:
        return None
    return float(results[0]["latitude"]), float(results[0]["longitude"])


def fetch_weather(first_ball_utc: str, venue: str | None) -> dict[str, Any]:
    coords = venue_coords(venue)
    if not coords:
        return {"status": "unavailable", "reason": f"Could not geocode venue: {venue}"}
    lat, lon = coords
    start = parse_utc(first_ball_utc) - timedelta(hours=1)
    end = parse_utc(first_ball_utc) + timedelta(hours=3)
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "hourly": "temperature_2m,precipitation_probability,relative_humidity_2m,cloud_cover,wind_speed_10m",
        "start_hour": start.strftime("%Y-%m-%dT%H:00"),
        "end_hour": end.strftime("%Y-%m-%dT%H:00"),
        "timezone": "UTC",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        data = http_get_json(url)
    except EspnLookupError as exc:
        return {"status": "unavailable", "reason": str(exc), "lat": lat, "lon": lon}
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    rows = []
    for i, t in enumerate(times):
        rows.append(
            {
                "time_utc": t,
                "temp_c": (hourly.get("temperature_2m") or [None])[i],
                "precip_prob_pct": (hourly.get("precipitation_probability") or [None])[i],
                "humidity_pct": (hourly.get("relative_humidity_2m") or [None])[i],
                "cloud_cover_pct": (hourly.get("cloud_cover") or [None])[i],
                "wind_kmh": (hourly.get("wind_speed_10m") or [None])[i],
            }
        )
    return {
        "status": "ok",
        "source": url,
        "lat": lat,
        "lon": lon,
        "hours": rows,
    }


def extract_squads(summary: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    for block in summary.get("squads") or []:
        team = (block.get("team") or {}).get("displayName") or (block.get("team") or {}).get("name")
        if not team:
            continue
        players = []
        for ath in block.get("athletes") or []:
            players.append(
                {
                    "name": ath.get("displayName") or ath.get("fullName") or ath.get("name") or "",
                    "role": ((ath.get("position") or {}).get("name") or ""),
                    "captain": "yes" if ath.get("captain") else "no",
                    "keeper": "yes" if ath.get("keeper") else "no",
                }
            )
        out[team] = [p for p in players if p["name"]]
    return out


def extract_h2h(summary: dict[str, Any], *, limit: int = 5) -> list[str]:
    lines: list[str] = []
    for block in summary.get("headToHeadGames") or []:
        for event in block.get("events") or []:
            date = event.get("gameDate") or ""
            home = event.get("homeTeamScore") or ""
            away = event.get("awayTeamScore") or ""
            note = event.get("matchNote") or event.get("gameResult") or ""
            opp = ((event.get("opponent") or {}).get("displayName") or "")
            lines.append(f"{date}: scores {home} vs {away} ({opp}); {note}".strip())
            if len(lines) >= limit:
                return lines
    return lines


def fetch_league_news() -> list[dict[str, str]]:
    url = f"https://site.api.espn.com/apis/site/v2/sports/cricket/{ESPN_LEAGUE_ID}/news"
    data = http_get_json(url)
    articles = []
    for art in data.get("articles") or []:
        articles.append(
            {
                "id": str(art.get("id") or ""),
                "headline": art.get("headline") or "",
                "description": art.get("description") or "",
                "published": art.get("published") or "",
                "url": ((art.get("links") or {}).get("web") or {}).get("href") or "",
            }
        )
    return articles


def relevant_news(articles: list[dict[str, str]], home: str, away: str, *, limit: int = 8) -> list[dict[str, str]]:
    home_n = normalize_team(home)
    away_n = normalize_team(away)
    home_short = home_n.replace("brisbane ", "").replace("sydney ", "").replace("melbourne ", "").replace("perth ", "").replace("adelaide ", "").replace("hobart ", "")
    away_short = away_n.replace("brisbane ", "").replace("sydney ", "").replace("melbourne ", "").replace("perth ", "").replace("adelaide ", "").replace("hobart ", "")
    scored: list[tuple[int, dict[str, str]]] = []
    for art in articles:
        blob = normalize_team(f"{art.get('headline','')} {art.get('description','')}")
        score = 0
        if home_n in blob:
            score += 4
        elif home_short and home_short in blob:
            score += 2
        if away_n in blob:
            score += 4
        elif away_short and away_short in blob:
            score += 2
        if "preview" in blob:
            score += 3
        if "availability" in blob or "squad" in blob:
            score += 1
        if "bbl" in blob or "big bash" in blob:
            score += 1
        # Deprioritize articles that only mention unrelated BBL clubs.
        if score:
            scored.append((score, art))
    scored.sort(key=lambda x: (-x[0], x[1].get("published") or ""), reverse=False)
    scored.sort(key=lambda x: -x[0])
    return [a for _, a in scored[:limit]]


def all_squad_players(squads: dict[str, list[dict[str, str]]]) -> list[dict[str, str]]:
    players: list[dict[str, str]] = []
    for team, rows in squads.items():
        for row in rows:
            players.append({**row, "team": team})
    return players


def _unique_surname_map(players: list[dict[str, str]]) -> dict[str, str]:
    counts: dict[str, int] = {}
    surnames: dict[str, str] = {}
    for p in players:
        name = p.get("name") or ""
        parts = name.split()
        if len(parts) < 2:
            continue
        sur = normalize_team(parts[-1])
        counts[sur] = counts.get(sur, 0) + 1
        surnames[sur] = name
    return {sur: full for sur, full in surnames.items() if counts.get(sur) == 1}


_UNAVAIL_HINT = re.compile(
    r"(miss(?:es|ing|ed)?|ruled out|unavailable|absent|sidelined|out of|won't be|"
    r"will not be|test (?:duty|squad|call[- ]?up)|ruled him out|family commitments|"
    r"knee injury|stress fracture|calf|hamstring)",
    re.I,
)


def derive_unavailable_players(
    squads: dict[str, list[dict[str, str]]],
    previews: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Heuristic: flag squad players mentioned near unavailability language in previews."""
    players = all_squad_players(squads)
    if not players:
        return []
    surname_map = _unique_surname_map(players)
    full_names = sorted({p["name"] for p in players if p.get("name")}, key=len, reverse=True)
    found: dict[str, str] = {}
    for prev in previews:
        text = prev.get("text") or ""
        if not text:
            continue
        # Scan windows around unavailability hints.
        for match in _UNAVAIL_HINT.finditer(text):
            start = max(0, match.start() - 140)
            end = min(len(text), match.end() + 140)
            window = text[start:end]
            window_n = normalize_team(window)
            hit = None
            for full in full_names:
                if normalize_team(full) in window_n:
                    hit = full
                    break
            if not hit:
                for sur, full in surname_map.items():
                    if re.search(rf"\b{re.escape(sur)}\b", window_n):
                        hit = full
                        break
            if hit and hit not in found:
                found[hit] = window.strip()
    return [{"name": name, "evidence": evidence[:220]} for name, evidence in found.items()]


def eligible_player_pool(squads: dict[str, list[dict[str, str]]], unavailable: set[str]) -> list[str]:
    """Every available squad/XI player. Role filters banned real T20 winners."""
    pool: list[str] = []
    seen: set[str] = set()
    for p in all_squad_players(squads):
        name = p.get("name") or ""
        if not name or name in unavailable or name in seen:
            continue
        seen.add(name)
        pool.append(name)
    return pool


def bowling_pool(squads: dict[str, list[dict[str, str]]], unavailable: set[str]) -> list[str]:
    # Min-overs econ winners are often part-timers; keep the full available list.
    return eligible_player_pool(squads, unavailable)


def batting_pool(squads: dict[str, list[dict[str, str]]], unavailable: set[str]) -> list[str]:
    return eligible_player_pool(squads, unavailable)


def fetch_story_text(article_id: str, *, max_chars: int = 4500) -> dict[str, str]:
    url = f"https://content.core.api.espn.com/v1/sports/news/{urllib.parse.quote(article_id)}"
    data = http_get_json(url)
    headlines = data.get("headlines") or []
    if not headlines:
        raise EspnLookupError(f"No headline body for article {article_id}")
    h = headlines[0]
    story_html = h.get("story") or ""
    text = strip_html(story_html)
    if len(text) > max_chars:
        text = text[: max_chars - 20].rsplit(" ", 1)[0] + " …"
    return {
        "id": article_id,
        "headline": h.get("headline") or h.get("title") or "",
        "published": h.get("published") or "",
        "text": text,
        "source": url,
    }


def format_context_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"Gathered at (UTC): {payload.get('gathered_at')}")
    lines.append(f"ESPN event id: {payload.get('espn_event_id')}")
    venue = payload.get("venue") or {}
    if venue:
        lines.append(
            f"Venue: {venue.get('name')} | city={venue.get('city')} | capacity={venue.get('capacity')}"
        )
    notes = payload.get("notes") or []
    if notes:
        lines.append("Match notes: " + "; ".join(notes))

    if payload.get("xi_locked"):
        lines.append(
            "\nOFFICIAL XI LOCKED from cricket.com.au / toss Teams tab "
            f"(source={payload.get('xi_source')}; ca_fixture_id={payload.get('ca_fixture_id')})."
        )
        if payload.get("xi_toss_result"):
            lines.append(f"Toss: {payload.get('xi_toss_result')}")
        xi = payload.get("xi") or {}
        for side in ("home", "away"):
            names = xi.get(side) or []
            if names:
                lines.append(f"XI {side}: " + ", ".join(str(n) for n in names))
        dfs = xi.get("designated_fielders") or {}
        if dfs:
            lines.append("Designated fielders (NOT in playing XI — do not pick):")
            for team, names in dfs.items():
                if names:
                    lines.append(f"  - {team}: " + ", ".join(str(n) for n in names))

    squads = payload.get("squads") or {}
    for team, players in squads.items():
        label = "OFFICIAL XI" if payload.get("xi_locked") else "SQUAD"
        lines.append(f"\n{label} — {team} ({len(players)} listed):")
        for p in players:
            bits = [p["name"]]
            if p.get("role"):
                bits.append(p["role"])
            if p.get("captain") == "yes":
                bits.append("captain")
            if p.get("keeper") == "yes":
                bits.append("keeper")
            lines.append("  - " + " | ".join(bits))

    unavailable = payload.get("unavailable_players") or []
    if unavailable:
        reason = (
            "designated fielders / non-XI"
            if payload.get("xi_locked")
            else "preview availability notes"
        )
        lines.append(f"\nUNAVAILABLE / DO NOT PICK for player markets (from {reason}):")
        for row in unavailable:
            lines.append(f"  - {row.get('name')}: {row.get('evidence')}")

    bat_pool = payload.get("batting_pool") or []
    bowl_pool = payload.get("bowling_pool") or []
    if bat_pool:
        bat_label = "official XI" if payload.get("xi_locked") else "squad minus unavailable"
        lines.append(f"\nELIGIBLE top-runs pool ({bat_label}): " + ", ".join(bat_pool))
    if bowl_pool:
        bowl_label = "official XI" if payload.get("xi_locked") else "squad minus unavailable"
        lines.append(f"\nELIGIBLE most-economical pool ({bowl_label}): " + ", ".join(bowl_pool))

    form_text = payload.get("season_form_text") or ""
    if form_text:
        lines.append("\n" + form_text)

    h2h = payload.get("head_to_head") or []
    if h2h:
        lines.append("\nRecent head-to-head:")
        for row in h2h:
            lines.append(f"  - {row}")

    weather = payload.get("weather") or {}
    if weather.get("status") == "ok":
        lines.append(
            f"\nWeather near first ball (Open-Meteo, lat={weather.get('lat')}, lon={weather.get('lon')}):"
        )
        for row in weather.get("hours") or []:
            lines.append(
                "  - {time_utc}: temp={temp_c}C precip_prob={precip_prob_pct}% "
                "humidity={humidity_pct}% cloud={cloud_cover_pct}% wind={wind_kmh}km/h".format(**row)
            )
    else:
        lines.append(f"\nWeather: unavailable ({weather.get('reason')})")

    news = payload.get("news") or []
    if news:
        lines.append("\nRecent ESPN headlines:")
        for n in news:
            lines.append(f"  - [{n.get('published')}] {n.get('headline')}: {n.get('description')}")

    previews = payload.get("previews") or []
    for prev in previews:
        lines.append(f"\nPREVIEW ARTICLE — {prev.get('headline')} ({prev.get('published')}):")
        lines.append(prev.get("text") or "")

    gaps = payload.get("gaps") or []
    if gaps:
        lines.append("\nGaps / fetch issues:")
        for g in gaps:
            lines.append(f"  - {g}")

    return "\n".join(lines).strip()


def gather_research_context(
    *,
    home: str,
    away: str,
    venue: str | None,
    first_ball_utc: str,
    match_id: str | None = None,
) -> dict[str, Any]:
    """Build research bundle for a fixture. Raises EspnLookupError if event cannot be resolved."""
    gaps: list[str] = []
    sources: list[str] = []
    event_id = find_event_id(home, away, first_ball_utc)
    sources.append(
        f"https://site.api.espn.com/apis/site/v2/sports/cricket/{ESPN_LEAGUE_ID}/summary?event={event_id}"
    )
    summary = fetch_summary(event_id)

    venue_info = ((summary.get("gameInfo") or {}).get("venue") or {})
    venue_name = venue_info.get("fullName") or venue or ""
    notes = []
    for n in summary.get("notes") or []:
        text = (n.get("text") or "").strip()
        if text:
            notes.append(text)

    squads = extract_squads(summary)
    if not squads:
        gaps.append("ESPN summary had no squad lists")

    h2h = extract_h2h(summary)

    news: list[dict[str, str]] = []
    previews: list[dict[str, str]] = []
    try:
        all_news = fetch_league_news()
        sources.append(f"https://site.api.espn.com/apis/site/v2/sports/cricket/{ESPN_LEAGUE_ID}/news")
        news = relevant_news(all_news, home, away)
        # Prefer match-specific / preview articles for full text (availability lives there).
        preview_candidates = [
            a
            for a in news
            if "preview" in normalize_team(a.get("headline") or "")
            or normalize_team(home).split()[-1] in normalize_team(a.get("headline") or "")
            or normalize_team(away).split()[-1] in normalize_team(a.get("headline") or "")
        ]
        if not preview_candidates:
            preview_candidates = news[:3]
        seen_ids: set[str] = set()
        for art in preview_candidates[:3]:
            aid = art.get("id") or ""
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)
            try:
                prev = fetch_story_text(aid)
                if prev.get("text"):
                    previews.append(prev)
                    sources.append(prev["source"])
            except EspnLookupError as exc:
                gaps.append(f"preview {aid}: {exc}")
    except EspnLookupError as exc:
        gaps.append(f"news: {exc}")

    weather = fetch_weather(first_ball_utc, venue_name or venue)
    if weather.get("status") == "ok" and weather.get("source"):
        sources.append(str(weather["source"]))
    elif weather.get("status") != "ok":
        gaps.append(f"weather: {weather.get('reason')}")

    unavailable = derive_unavailable_players(squads, previews)
    unavailable_names = {u["name"] for u in unavailable}
    bat_pool = batting_pool(squads, unavailable_names)
    bowl_pool = bowling_pool(squads, unavailable_names)

    season_form: dict[str, Any] = {}
    season_form_text = ""
    try:
        from season_form import format_season_form_for_squads, gather_season_form

        season_form = gather_season_form(
            before_utc=first_ball_utc,
            exclude_match_id=match_id,
        )
        season_form_text = format_season_form_for_squads(season_form, squads)
        sources.extend(season_form.get("sources") or [])
        gaps.extend(season_form.get("gaps") or [])
    except Exception as exc:  # noqa: BLE001
        gaps.append(f"season form: {exc}")

    payload: dict[str, Any] = {
        "gathered_at": iso_z(utc_now()),
        "espn_event_id": event_id,
        "venue": {
            "name": venue_name,
            "city": ((venue_info.get("address") or {}).get("city") or ""),
            "capacity": venue_info.get("capacity"),
        },
        "notes": notes,
        "squads": squads,
        "unavailable_players": unavailable,
        "batting_pool": bat_pool,
        "bowling_pool": bowl_pool,
        "season_form": {
            "matches_used": season_form.get("matches_used") or 0,
            "players": season_form.get("players") or {},
        },
        "season_form_text": season_form_text,
        "head_to_head": h2h,
        "news": news,
        "previews": previews,
        "weather": weather,
        "sources": sources,
        "gaps": gaps,
    }
    payload["context_text"] = format_context_text(payload)

    useful = bool(squads) or bool(previews) or bool(news)
    if not useful:
        raise EspnLookupError(
            f"Research context empty for {home} vs {away} (event {event_id}); gaps={gaps}"
        )
    return payload
