#!/usr/bin/env python3
"""Offline tests for prediction validation and scoring helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from run import (  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
