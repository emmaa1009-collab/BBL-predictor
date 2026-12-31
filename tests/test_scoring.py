#!/usr/bin/env python3
"""Offline tests for prediction validation and scoring helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from datetime import datetime, timedelta, timezone

from run import (  # noqa: E402
    FatalError,
    XI_LOCK_MINUTES,
    apply_finals_update,
    finals_needs_fill,
    format_actual_most_economical,
    format_actual_top_runs,
    format_player_market_cell,
    in_xi_lock_window,
    normalize_team_name,
    player_hit,
    player_shortlists_too_thin,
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

    def test_validate_requires_six_candidates_when_pool_allows(self) -> None:
        fx = {
            "match_id": "x",
            "first_ball_utc": "2026-12-15T08:15:00Z",
            "venue": "Gabba",
        }
        pool = [f"P{i}" for i in range(1, 9)]
        version = {
            "research": {"batting_pool": pool, "bowling_pool": pool, "unavailable_players": []},
            "markets": {
                "winner": {
                    "status": "ok",
                    "home_win_prob": 0.55,
                    "away_win_prob": 0.45,
                    "predicted_margin": 8,
                    "predicted_winner": "home",
                    "reasoning": "form",
                },
                "top_runs": {
                    "status": "ok",
                    "candidates": pool[:4],
                    "pick": "P1",
                    "probs": {n: 0.25 for n in pool[:4]},
                    "reasoning": "short",
                },
                "most_economical": {
                    "status": "refuse",
                    "reason": "n/a",
                },
            },
        }
        out = validate_prediction_version(version, fx)
        self.assertEqual(player_shortlists_too_thin(out), ["top_runs"])
        version["markets"]["top_runs"]["candidates"] = pool[:6]
        version["markets"]["top_runs"]["probs"] = {n: 1 / 6 for n in pool[:6]}
        out = validate_prediction_version(version, fx)
        self.assertEqual(len(out["markets"]["top_runs"]["candidates"]), 6)
        self.assertEqual(player_shortlists_too_thin(out), [])

    def test_needs_xi_hold_inside_lead_without_lock(self) -> None:
        from run import needs_xi_hold

        first = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)
        fx = {
            "match_id": "2099-01-01_men_hold-test_no-file",
            "home": "Melbourne Renegades",
            "away": "Sydney Sixers",
            "first_ball_utc": "2027-01-01T05:00:00Z",
        }
        self.assertTrue(needs_xi_hold(fx, first - timedelta(minutes=90)))
        self.assertFalse(needs_xi_hold(fx, first - timedelta(minutes=160)))
        self.assertFalse(needs_xi_hold(fx, first))

    def test_xi_lock_window_starts_forty_minutes_out(self) -> None:
        first = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(XI_LOCK_MINUTES, 40)
        self.assertFalse(in_xi_lock_window(first, first - timedelta(minutes=41)))
        self.assertTrue(in_xi_lock_window(first, first - timedelta(minutes=40)))
        self.assertTrue(in_xi_lock_window(first, first - timedelta(minutes=5)))
        self.assertFalse(in_xi_lock_window(first, first))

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
