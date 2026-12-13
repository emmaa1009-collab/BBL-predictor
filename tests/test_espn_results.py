#!/usr/bin/env python3
"""Offline tests for ESPN result parsing helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from espn_results import (  # noqa: E402
    most_economical_from_bowlers,
    parse_bowling_from_html,
    parse_final_from_summary,
    parse_margin,
    top_runs_from_leaders,
)


SAMPLE_BOWLING_HTML = """
<tr><td><a title="View the player profile of Cooper Connolly">CPL Connolly</a></td>
<td class="highlight mobile active"></td><td>3</td><td>1</td><td>19</td><td>1</td><td>6.33</td>
<td>12</td><td>1</td><td>1</td><td>1</td><td>0</td><td class="highlight active"></td></tr>
<tr><td><a title="View the player profile of Lance Morris">LR Morris</a></td>
<td class="highlight mobile active"></td><td>4</td><td>0</td><td>24</td><td>2</td><td>6</td>
<td>12</td><td>3</td><td>0</td><td>1</td><td>0</td><td class="highlight active"></td></tr>
<tr><td><a title="View the player profile of Ben Manenti">BAD Manenti</a></td>
<td class="highlight mobile active"></td><td>1</td><td>0</td><td>9</td><td>0</td><td>9</td>
<td>0</td><td>1</td><td>0</td><td>0</td><td>0</td><td class="highlight active"></td></tr>
"""


class EspnResultsTests(unittest.TestCase):
    def test_parse_bowling_skips_under_min_overs(self) -> None:
        bowlers = parse_bowling_from_html(SAMPLE_BOWLING_HTML, min_overs=2.0)
        names = [b["player"] for b in bowlers]
        self.assertIn("Lance Morris", names)
        self.assertIn("Cooper Connolly", names)
        self.assertNotIn("Ben Manenti", names)
        best = most_economical_from_bowlers(bowlers)
        self.assertEqual(best["player"], "Lance Morris")
        self.assertEqual(best["economy"], 6.0)

    def test_top_runs_tie(self) -> None:
        summary = {
            "leaders": [
                {
                    "linescores": [
                        {
                            "leaders": [
                                {
                                    "name": "runs",
                                    "leaders": [
                                        {
                                            "value": "63",
                                            "athlete": {"displayName": "Michael Bracewell"},
                                        }
                                    ],
                                }
                            ]
                        }
                    ]
                },
                {
                    "linescores": [
                        {
                            "leaders": [
                                {
                                    "name": "runs",
                                    "leaders": [
                                        {
                                            "value": "63",
                                            "athlete": {"displayName": "Ashton Turner"},
                                        }
                                    ],
                                }
                            ]
                        }
                    ]
                },
            ]
        }
        top = top_runs_from_leaders(summary)
        self.assertEqual(top["runs"], 63)
        self.assertEqual(set(top["tied_players"]), {"Michael Bracewell", "Ashton Turner"})

    def test_parse_margin_wickets(self) -> None:
        self.assertEqual(parse_margin("Scorchers won by 4 wkts (15b rem)", 163, 164), 4)
        self.assertEqual(parse_margin("Heat won by 22 runs", 180, 158), 22)

    def test_parse_final_summary(self) -> None:
        summary = {
            "header": {
                "id": "1545498",
                "competitions": [
                    {
                        "status": {
                            "summary": "Scorchers won by 4 wkts (15b rem)",
                            "type": {"state": "post", "detail": "Final"},
                        },
                        "competitors": [
                            {
                                "homeAway": "home",
                                "winner": "false",
                                "score": "163/6",
                                "team": {"displayName": "Melbourne Renegades"},
                                "linescores": [{"runs": 163, "wickets": 6}],
                            },
                            {
                                "homeAway": "away",
                                "winner": "true",
                                "score": "164/6",
                                "team": {"displayName": "Perth Scorchers"},
                                "linescores": [{"runs": 0}, {"runs": 164, "wickets": 6}],
                            },
                        ],
                    }
                ],
            },
            "leaders": [
                {
                    "linescores": [
                        {
                            "leaders": [
                                {
                                    "name": "runs",
                                    "leaders": [
                                        {
                                            "value": "63",
                                            "athlete": {"displayName": "Michael Bracewell"},
                                        }
                                    ],
                                }
                            ]
                        }
                    ]
                },
                {
                    "linescores": [
                        {
                            "leaders": [
                                {
                                    "name": "runs",
                                    "leaders": [
                                        {
                                            "value": "63",
                                            "athlete": {"displayName": "Ashton Turner"},
                                        }
                                    ],
                                }
                            ]
                        }
                    ]
                },
            ],
        }
        result = parse_final_from_summary(
            summary,
            home="Melbourne Renegades",
            away="Perth Scorchers",
            scorecard_html=SAMPLE_BOWLING_HTML,
        )
        self.assertEqual(result["status"], "final")
        self.assertEqual(result["winner"], "away")
        self.assertEqual(result["home_score"], 163)
        self.assertEqual(result["away_score"], 164)
        self.assertEqual(result["margin"], 4)
        self.assertEqual(result["most_economical"]["player"], "Lance Morris")
        self.assertEqual(set(result["top_runs"]["tied_players"]), {"Michael Bracewell", "Ashton Turner"})


if __name__ == "__main__":
    unittest.main()
