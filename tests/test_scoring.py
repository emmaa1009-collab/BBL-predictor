#!/usr/bin/env python3
"""Offline tests for prediction validation and scoring helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from run import (  # noqa: E402
    apply_finals_update,
    finals_needs_fill,
    format_actual_most_economical,
    format_actual_top_runs,
    format_player_market_cell,
    normalize_team_name,
    player_hit,
    score_player_market,
    score_winner,
    validate_prediction_version,
)


class ScoringTests(unittest.TestCase):
    def test_validate_normalises_winner_probs(self) -> None:
        fx = {
            "match_id": "x",
            "first_ball_utc": "2026-12-15T08:15:00Z",
            "venue": "Gabba",
        }
        version = {
            "markets": {
                "winner": {
                    "status": "ok",
                    "home_win_prob": 0.6,
                    "away_win_prob": 0.4,
                    "predicted_margin": 10,
                    "predicted_winner": "home",
                    "reasoning": "form",
                },
                "top_runs": {
                    "status": "ok",
                    "candidates": ["A", "B"],
                    "pick": "A",
                    "probs": {"A": 2, "B": 1},
                    "reasoning": "opener",
                },
                "most_economical": {
                    "status": "refuse",
                    "reason": "no XI",
                },
            }
        }
        out = validate_prediction_version(version, fx)
        self.assertAlmostEqual(out["markets"]["winner"]["home_win_prob"], 0.6)
        self.assertAlmostEqual(out["markets"]["top_runs"]["probs"]["A"], 2 / 3, places=3)
        self.assertEqual(out["markets"]["most_economical"]["status"], "refuse")

    def test_winner_brier_and_hit(self) -> None:
        market = {
            "status": "ok",
            "home_win_prob": 0.7,
            "away_win_prob": 0.3,
            "predicted_winner": "home",
            "predicted_margin": 12,
        }
        result = {"winner": "home", "margin": 10}
        scored = score_winner(market, result)
        assert scored is not None
        self.assertEqual(scored["hit"], 1.0)
        self.assertAlmostEqual(scored["brier"], (1 - 0.7) ** 2)
        self.assertEqual(scored["margin_error"], 2)

    def test_player_tie_half_hit(self) -> None:
        self.assertEqual(player_hit("A", {"tied_players": ["A", "B"], "runs": 50}), 0.5)
        market = {
            "status": "ok",
            "candidates": ["A", "B", "C"],
            "pick": "A",
            "probs": {"A": 0.5, "B": 0.3, "C": 0.2},
        }
        scored = score_player_market(market, {"tied_players": ["A", "B"], "runs": 50})
        assert scored is not None
        self.assertEqual(scored["hit"], 0.5)

    def test_format_actual_player_markets(self) -> None:
        self.assertEqual(
            format_actual_top_runs({"player": "Josh Philippe", "runs": 94}),
            "Josh Philippe 94",
        )
        self.assertEqual(
            format_actual_top_runs(
                {"tied_players": ["Michael Bracewell", "Ashton Turner"], "runs": 63}
            ),
            "Michael Bracewell / Ashton Turner 63",
        )
        self.assertEqual(
            format_actual_most_economical(
                {"player": "Joel Davies", "economy": 4.0, "overs": 2.0}
            ),
            "Joel Davies 4.00 (2 ov)",
        )
        miss_cell = format_player_market_cell(
            {"status": "ok", "pick": "Matthew Kuhnemann"},
            {"player": "Joel Davies", "economy": 4.0, "overs": 2.0},
            kind="most_economical",
            score={"hit": 0.0},
        )
        self.assertEqual(miss_cell, "Matthew Kuhnemann → Joel Davies 4.00 (2 ov)")
        hit_cell = format_player_market_cell(
            {"status": "ok", "pick": "Josh Philippe"},
            {"player": "Josh Philippe", "runs": 94},
            kind="top_runs",
            score={"hit": 1.0},
        )
        self.assertEqual(hit_cell, "Josh Philippe 94")

    def test_finals_fill_blanks_only(self) -> None:
        fx = {
            "match_id": "2027-01-19_men_qualifier",
            "stage": "qualifier",
            "home": None,
            "away": None,
            "venue": "TBA",
            "first_ball_utc": "2027-01-19T08:30:00Z",
        }
        self.assertTrue(finals_needs_fill(fx))
        changed = apply_finals_update(
            fx,
            {
                "home": "Sydney Sixers Men",
                "away": "Perth Scorchers",
                "venue": "SCG, Sydney",
                "first_ball_utc": "2027-01-19T03:00:00Z",
            },
        )
        self.assertEqual(fx["home"], "Sydney Sixers")
        self.assertEqual(fx["away"], "Perth Scorchers")
        self.assertEqual(fx["venue"], "SCG, Sydney")
        self.assertEqual(fx["first_ball_utc"], "2027-01-19T03:00:00Z")
        self.assertIn("home", changed)

        # Second pass must not overwrite named teams/venue.
        changed2 = apply_finals_update(
            fx,
            {
                "home": "Brisbane Heat",
                "away": "Melbourne Stars",
                "venue": "The Gabba, Brisbane",
                "first_ball_utc": "2027-01-19T09:00:00Z",
            },
        )
        self.assertEqual(changed2, {})
        self.assertEqual(fx["home"], "Sydney Sixers")
        self.assertEqual(fx["venue"], "SCG, Sydney")
        self.assertEqual(normalize_team_name("Hobart Hurricanes Men"), "Hobart Hurricanes")


if __name__ == "__main__":
    unittest.main()
