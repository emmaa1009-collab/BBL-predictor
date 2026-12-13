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


def relevant_news(articles: list[dict[str, str]], home: str, away: str, *, limit: int = 6) -> list[dict[str, str]]:
    needles = [normalize_team(home), normalize_team(away), "bbl", "big bash"]
    scored: list[tuple[int, dict[str, str]]] = []
    for art in articles:
        blob = normalize_team(f"{art.get('headline','')} {art.get('description','')}")
        score = 0
        if normalize_team(home) in blob:
            score += 3
        if normalize_team(away) in blob:
            score += 3
        if "bbl" in blob or "big bash" in blob:
            score += 1
        if score:
            scored.append((score, art))
    scored.sort(key=lambda x: (-x[0], x[1].get("published") or ""), reverse=False)
    scored.sort(key=lambda x: -x[0])
    # Prefer match-specific, then recent BBL.
    out = [a for _, a in scored[:limit]]
    if len(out) < limit:
        for art in articles:
            if art in out:
                continue
            blob = normalize_team(f"{art.get('headline','')} {art.get('description','')}")
            if any(n in blob for n in needles):
                out.append(art)
            if len(out) >= limit:
                break
    return out[:limit]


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

    squads = payload.get("squads") or {}
    for team, players in squads.items():
        lines.append(f"\nSQUAD — {team} ({len(players)} listed):")
        for p in players:
            bits = [p["name"]]
            if p.get("role"):
                bits.append(p["role"])
            if p.get("captain") == "yes":
                bits.append("captain")
            if p.get("keeper") == "yes":
                bits.append("keeper")
            lines.append("  - " + " | ".join(bits))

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
        for art in news[:2]:
            aid = art.get("id") or ""
            if not aid:
                continue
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
