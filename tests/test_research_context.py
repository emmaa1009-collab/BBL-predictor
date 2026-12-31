#!/usr/bin/env python3
"""Offline tests for research context helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from research_context import (  # noqa: E402
    bowling_pool,
    derive_unavailable_players,
    extract_h2h,
    extract_squads,
    format_context_text,
    relevant_news,
    strip_html,
    venue_coords,
)


class ResearchContextTests(unittest.TestCase):
    def test_strip_html(self) -> None:
        self.assertEqual(strip_html("<p><b>Captain</b> Jack</p>"), "Captain Jack")

    def test_venue_coords_known(self) -> None:
        coords = venue_coords("The Gabba, Brisbane")
        self.assertIsNotNone(coords)
        assert coords is not None
        self.assertAlmostEqual(coords[0], -27.4858, places=3)

    def test_extract_squads_and_h2h(self) -> None:
        summary = {
            "squads": [
                {
                    "team": {"displayName": "Brisbane Heat"},
                    "athletes": [
                        {
                            "displayName": "Usman Khawaja",
                            "position": {"name": "Top-order batter"},
                            "captain": False,
                            "keeper": False,
                        }
                    ],
                }
            ],
            "headToHeadGames": [
                {
                    "events": [
                        {
                            "gameDate": "2026-01-18T08:15Z",
                            "homeTeamScore": "171/9",
                            "awayTeamScore": "177/5",
                            "matchNote": "Sydney Sixers 2, Brisbane Heat 0",
                            "opponent": {"displayName": "Sydney Sixers"},
                        }
                    ]
                }
            ],
        }
        squads = extract_squads(summary)
        self.assertEqual(squads["Brisbane Heat"][0]["name"], "Usman Khawaja")
        h2h = extract_h2h(summary)
        self.assertTrue(any("Sydney Sixers" in row for row in h2h))

    def test_relevant_news_prefers_match_teams(self) -> None:
        articles = [
            {
                "id": "1",
                "headline": "Ashes update",
                "description": "Australia vs England",
                "published": "2026-12-13T01:00:00Z",
            },
            {
                "id": "2",
                "headline": "BBL previews: Brisbane Heat vs Sydney Sixers",
                "description": "Khawaja and Edwards",
                "published": "2026-12-13T08:00:00Z",
            },
            {
                "id": "3",
                "headline": "Maxwell narrows focus on drought-breaking BBL crown",
                "description": "Stars skipper",
                "published": "2026-12-14T06:40:14Z",
            },
        ]
        picked = relevant_news(articles, "Brisbane Heat", "Sydney Sixers", limit=2)
        self.assertEqual(picked[0]["id"], "2")
        self.assertNotEqual(picked[0]["id"], "3")

    def test_derive_unavailable_and_bowling_pool(self) -> None:
        squads = {
            "Brisbane Heat": [
                {"name": "Matthew Kuhnemann", "role": "Bowler", "captain": "no", "keeper": "no"},
                {"name": "Spencer Johnson", "role": "Bowler", "captain": "no", "keeper": "no"},
                {"name": "Usman Khawaja", "role": "Top-order batter", "captain": "no", "keeper": "no"},
            ]
        }
        previews = [
            {
                "headline": "preview",
                "text": (
                    "Availability issues Heat will be impacted with Neser part of the New Zealand "
                    "Test squad. Matt Kuhnemann's call up to the Test squad is a curveball for Heat."
                ),
            }
        ]
        unavailable = derive_unavailable_players(squads, previews)
        names = {u["name"] for u in unavailable}
        self.assertIn("Matthew Kuhnemann", names)
        pool = bowling_pool(squads, names)
        self.assertIn("Spencer Johnson", pool)
        self.assertIn("Usman Khawaja", pool)
        self.assertNotIn("Matthew Kuhnemann", pool)

    def test_format_context_includes_sections(self) -> None:
        text = format_context_text(
            {
                "gathered_at": "2026-12-13T10:00:00Z",
                "espn_event_id": "1545499",
                "venue": {"name": "Gabba", "city": "Brisbane", "capacity": 37000},
                "notes": ["night match"],
                "squads": {
                    "Brisbane Heat": [
                        {"name": "Usman Khawaja", "role": "Batter", "captain": "no", "keeper": "no"}
                    ]
                },
                "head_to_head": ["2026-01-18: scores 171/9 vs 177/5"],
                "weather": {
                    "status": "ok",
                    "lat": -27.5,
                    "lon": 153.0,
                    "hours": [
                        {
                            "time_utc": "2026-12-15T08:00",
                            "temp_c": 26.0,
                            "precip_prob_pct": 1,
                            "humidity_pct": 70,
                            "cloud_cover_pct": 60,
                            "wind_kmh": 12.0,
                        }
                    ],
                },
                "news": [
                    {
                        "headline": "Preview",
                        "description": "Form guide",
                        "published": "2026-12-13T08:00:00Z",
                    }
                ],
                "previews": [
                    {
                        "headline": "Full preview",
                        "published": "2026-12-13T08:00:00Z",
                        "text": "Availability issues listed.",
                    }
                ],
                "gaps": [],
                "season_form_text": (
                    "BBL|16 season form from 2 completed matches "
                    "(use this over reputation / famous names):\n"
                    "  Brisbane Heat:\n"
                    "    - Usman Khawaja: 2 mat; bat 80 r @ 40.0 avg, SR 130"
                ),
            }
        )
        self.assertIn("SQUAD — Brisbane Heat", text)
        self.assertIn("Weather near first ball", text)
        self.assertIn("Availability issues listed.", text)
        self.assertIn("BBL|16 season form from 2 completed matches", text)
        self.assertIn("Usman Khawaja: 2 mat", text)


if __name__ == "__main__":
    unittest.main()
