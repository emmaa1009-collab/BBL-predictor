#!/usr/bin/env python3
"""Watchdog: fail if forecasts or results are stale inside the season window."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

# Reuse helpers from run.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import (  # noqa: E402
    RESULT_LOCK_HOURS,
    FatalError,
    fixture_predictable,
    inside_season_window,
    iso_z,
    latest_pre_first_ball_version,
    load_fixtures,
    load_prediction_doc,
    load_result,
    parse_utc,
    utc_now,
)


def main() -> int:
    now = utc_now()
    print(f"[watchdog] now={iso_z(now)}", flush=True)
    fixtures = load_fixtures()
    problems: list[str] = []

    for fx in fixtures:
        if not fixture_predictable(fx):
            continue
        first_ball = parse_utc(fx["first_ball_utc"])
        hours_to_ball = (first_ball - now).total_seconds() / 3600.0

        # Matches with first ball in <4h and no pre-first-ball winner prediction.
        # Avoid alerting at 8–12h out before scheduled predict crons have run.
        if 0.0 < hours_to_ball <= 4.0:
            doc = load_prediction_doc(fx["match_id"])
            version = latest_pre_first_ball_version(doc, first_ball)
            winner = ((version or {}).get("markets") or {}).get("winner") or {}
            if winner.get("status") not in {"ok", "refuse"}:
                problems.append(
                    f"missing winner prediction for {fx['match_id']} "
                    f"(first ball in {hours_to_ball:.1f}h)"
                )

        # Finished matches still pending/missing after lock window.
        if now >= first_ball + timedelta(hours=RESULT_LOCK_HOURS):
            result = load_result(fx["match_id"])
            if not result or result.get("status") != "final":
                problems.append(
                    f"missing final result for {fx['match_id']} "
                    f"(>{RESULT_LOCK_HOURS}h after first ball)"
                )

    if problems:
        print("WATCHDOG FAILURES:", file=sys.stderr, flush=True)
        for problem in problems:
            print(f" - {problem}", file=sys.stderr, flush=True)
        # Outside season, report but do not fail CI noise before opening day.
        if inside_season_window(now):
            return 1
        print("[watchdog] outside season window — reported only", flush=True)
        return 0

    print("[watchdog] ok", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FatalError as exc:
        print(f"FATAL: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc
