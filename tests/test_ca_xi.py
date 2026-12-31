#!/usr/bin/env python3
"""Offline tests for cricket.com.au XI parsing."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ca_xi import (  # noqa: E402
    club_name,
    extract_espn_roster_xi,
    match_number_from_name,
    parse_xi_from_scorecard,
    pools_from_xi,
    xi_fingerprint,
    xi_to_squads,
)


def _player(
    *,
    pid: int,
    team_id: int,
    name: str,
    order: int,
    player_type: str = "Batter",
    designated: bool = False,
    captain: bool = False,
) -> dict:
    return {
        "id": pid,
        "teamId": team_id,
        "displayName": name,
        "name": name,
        "order": order,
        "type": player_type,
        "isDesignatedFielder": designated,
        "isCaptain": captain,
        "isWicketKeeper": "Keep" in player_type,
    }


class CaXiTests(unittest.TestCase):
    def test_club_name_strips_men(self) -> None:
        self.assertEqual(club_name("Brisbane Heat Men"), "brisbane heat")
        self.assertEqual(club_name("Sydney Sixers"), "sydney sixers")

    def test_match_number_from_name(self) -> None:
        self.assertEqual(match_number_from_name("Match 3"), 3)
        self.assertIsNone(match_number_from_name("Qualifier"))

    def test_parse_xi_ready_excludes_designated_fielder(self) -> None:
        home_players = [
            _player(pid=i, team_id=103, name=f"Home {i}", order=i, player_type="Batter")
            for i in range(1, 12)
        ]
        home_players.append(
            _player(
                pid=99,
                team_id=103,
                name="Home DF",
                order=12,
                player_type="Wicket Keeper",
                designated=True,
            )
        )
        away_players = [
            _player(
                pid=100 + i,
                team_id=109,
                name=f"Away {i}",
                order=i,
                player_type="Bowler" if i > 7 else "Batter",
            )
            for i in range(1, 12)
        ]
        away_players[4]["isCaptain"] = True
        away_players[4]["type"] = "Allrounder"
        card = {
            "fixture": {
                "id": 40720,
                "tossResult": "Home won the toss",
                "homeTeam": {"id": 103, "name": "Brisbane Heat Men", "shortName": "HEA"},
                "awayTeam": {"id": 109, "name": "Sydney Sixers Men", "shortName": "SIX"},
            },
            "players": home_players + away_players,
        }
        parsed = parse_xi_from_scorecard(card)
        self.assertEqual(parsed["status"], "ready")
        self.assertEqual(len(parsed["home"]["xi"]), 11)
        self.assertEqual(parsed["home"]["designated_fielders"], ["Home DF"])
        self.assertNotIn("Home DF", [p["name"] for p in parsed["home"]["xi"]])
        bat, bowl = pools_from_xi(parsed)
        self.assertEqual(len(bat), 22)
        self.assertEqual(len(bowl), 22)
        self.assertEqual(bat, bowl)
        self.assertIn("Home 1", bowl)
        squads = xi_to_squads(parsed)
        self.assertEqual(len(squads), 2)
        self.assertTrue(xi_fingerprint(parsed))

    def test_parse_xi_tba_when_empty(self) -> None:
        card = {
            "fixture": {
                "id": 40721,
                "tossResult": "",
                "homeTeam": {"id": 107, "name": "Sydney Thunder Men", "shortName": "THU"},
                "awayTeam": {"id": 104, "name": "Adelaide Strikers Men", "shortName": "STR"},
            },
            "players": [],
        }
        parsed = parse_xi_from_scorecard(card)
        self.assertEqual(parsed["status"], "tba")
        self.assertFalse(parsed["home"]["published"])

    def test_extract_espn_roster_xi(self) -> None:
        def roster_rows(prefix: str, n: int = 11) -> list[dict]:
            return [
                {
                    "starter": True,
                    "active": True,
                    "captain": i == 1,
                    "athlete": {"displayName": f"{prefix}{i}"},
                    "position": {"name": "Bowler" if i > 8 else "Batter"},
                }
                for i in range(1, n + 1)
            ]

        summary = {
            "rosters": [
                {
                    "homeAway": "home",
                    "team": {"displayName": "Sydney Thunder"},
                    "roster": roster_rows("T")
                    + [
                        {
                            "starter": False,
                            "active": False,
                            "athlete": {"displayName": "Thunder DF"},
                            "position": {"name": "Batter"},
                        }
                    ],
                },
                {
                    "homeAway": "away",
                    "team": {"displayName": "Adelaide Strikers"},
                    "roster": roster_rows("S"),
                },
            ]
        }
        xi = extract_espn_roster_xi(summary)
        self.assertIsNotNone(xi)
        assert xi is not None
        self.assertEqual(xi["status"], "ready")
        self.assertEqual(len(xi["home"]["xi"]), 11)
        self.assertIn("Thunder DF", xi["home"]["designated_fielders"])


if __name__ == "__main__":
    unittest.main()
