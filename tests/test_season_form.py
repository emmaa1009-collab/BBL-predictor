#!/usr/bin/env python3
"""Offline tests for BBL|16 season-form aggregation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from season_form import (  # noqa: E402
    aggregate_form,
    balls_to_cricket_overs,
    cricket_overs_to_balls,
    format_player_form,
    lookup_form,
    roster_player_stats,
)


def _stat(name: str, value: float) -> dict:
    return {"name": name, "value": value, "displayValue": str(value)}


def _period(period: int, stats: list[dict], *, duplicate_nested: bool = True) -> dict:
    block = {
        "categories": [{"name": "general", "stats": stats}],
    }
    payload: dict = {"period": period, "statistics": block}
    if duplicate_nested:
        payload["linescores"] = [{"statistics": block}]
    return payload


class SeasonFormTests(unittest.TestCase):
    def test_cricket_overs_round_trip(self) -> None:
        self.assertEqual(cricket_overs_to_balls(3.4), 22)
        self.assertAlmostEqual(balls_to_cricket_overs(22), 3.4)

    def test_roster_stats_do_not_double_count_nested_copies(self) -> None:
        summary = {
            "rosters": [
                {
                    "team": {"displayName": "Adelaide Strikers"},
                    "roster": [
                        {
                            "athlete": {"displayName": "Haris Rauf"},
                            "linescores": [
                                _period(
                                    1,
                                    [
                                        _stat("runs", 0),
                                        _stat("ballsFaced", 0),
                                        _stat("batted", 0),
                                    ],
                                ),
                                _period(
                                    2,
                                    [
                                        _stat("balls", 22),
                                        _stat("overs", 3.4),
                                        _stat("conceded", 17),
                                        _stat("wickets", 4),
                                        _stat("inningsBowled", 1),
                                    ],
                                ),
                            ],
                        },
                        {
                            "athlete": {"displayName": "Ben Stokes"},
                            "linescores": [
                                _period(
                                    1,
                                    [
                                        _stat("runs", 59),
                                        _stat("ballsFaced", 46),
                                        _stat("batted", 1),
                                    ],
                                )
                            ],
                        },
                    ],
                }
            ]
        }
        rows = {r["name"]: r for r in roster_player_stats(summary)}
        self.assertEqual(rows["Haris Rauf"]["bowl_balls"], 22)
        self.assertEqual(rows["Haris Rauf"]["conceded"], 17)
        self.assertEqual(rows["Haris Rauf"]["wickets"], 4)
        self.assertEqual(rows["Ben Stokes"]["runs"], 59)
        self.assertEqual(rows["Ben Stokes"]["balls_faced"], 46)
        self.assertEqual(rows["Ben Stokes"]["innings_batted"], 1)

    def test_nested_dismissal_runs_are_ignored(self) -> None:
        summary = {
            "rosters": [
                {
                    "team": {"displayName": "Melbourne Stars"},
                    "roster": [
                        {
                            "athlete": {"displayName": "Ben Stokes"},
                            "linescores": [
                                {
                                    "period": 1,
                                    "statistics": {
                                        "categories": [
                                            {
                                                "name": "general",
                                                "stats": [
                                                    _stat("runs", 59),
                                                    _stat("ballsFaced", 46),
                                                    _stat("batted", 1),
                                                ],
                                            }
                                        ],
                                        "batting": {
                                            "outDetails": {
                                                "details": {"innings": {"runs": 114, "wickets": 3}}
                                            }
                                        },
                                    },
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        rows = roster_player_stats(summary)
        self.assertEqual(rows[0]["runs"], 59)

    def test_aggregate_and_lookup(self) -> None:
        form = aggregate_form(
            [
                [
                    {
                        "name": "Haris Rauf",
                        "runs": 0,
                        "balls_faced": 0,
                        "innings_batted": 0,
                        "bowl_balls": 22,
                        "conceded": 17,
                        "wickets": 4,
                        "innings_bowled": 1,
                    }
                ],
                [
                    {
                        "name": "Haris Rauf",
                        "runs": 4,
                        "balls_faced": 3,
                        "innings_batted": 1,
                        "bowl_balls": 24,
                        "conceded": 20,
                        "wickets": 1,
                        "innings_bowled": 1,
                    }
                ],
            ]
        )
        row = lookup_form(form, "Haris Rauf")
        assert row is not None
        self.assertEqual(row["matches"], 2)
        self.assertEqual(row["bowl_balls"], 46)
        text = format_player_form(row)
        self.assertIn("2 mat", text)
        self.assertIn("econ", text)
        self.assertIsNone(lookup_form(form, "Nobody Here"))


if __name__ == "__main__":
    unittest.main()
