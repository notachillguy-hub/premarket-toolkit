#!/usr/bin/env python3
"""Cheap NYSE session check (America/New_York).

Prints OPEN (exit 0) if today is a regular or early-close NYSE session.
Prints CLOSED <reason> (exit 1) on weekends and full-day NYSE holidays.

Holiday and early-close dates for 2026–2027 must stay in sync with
HOLIDAYS / EARLY_CLOSE in watcher.py.
Early close is 13:00 ET. 2026-11-26 is Thanksgiving (closed);
2026-11-27 is an early-close session (open).

Usage:
  python3 scripts/market_open.py
  python3 scripts/market_open.py --date 2026-11-27
  python3 scripts/market_open.py --selftest
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# Full-day closures. Values are the short reason printed after CLOSED.
HOLIDAYS: dict[str, str] = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth",
    "2026-07-03": "Independence Day",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving",
    "2026-12-25": "Christmas",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth",
    "2027-07-05": "Independence Day",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving",
    "2027-12-24": "Christmas",
}

# Sessions that close at 13:00 ET, not full-day holidays.
EARLY_CLOSE: dict[str, str] = {
    "2026-11-27": "13:00 ET",
    "2026-12-24": "13:00 ET",
    "2027-11-26": "13:00 ET",
}

EARLY_CLOSE_CLOCK = "13:00 ET"


def session_date(raw: str | None) -> date:
    if raw:
        return date.fromisoformat(raw)
    return datetime.now(NY).date()


def status(d: date) -> tuple[str, int]:
    """Return (line, exit_code)."""
    iso = d.isoformat()
    if iso in HOLIDAYS:
        return f"CLOSED {HOLIDAYS[iso]}", 1
    if d.weekday() >= 5:
        return "CLOSED weekend", 1
    if iso in EARLY_CLOSE:
        return f"OPEN early-close {EARLY_CLOSE.get(iso, EARLY_CLOSE_CLOCK)}", 0
    return "OPEN", 0


def selftest() -> int:
    cases: list[tuple[str, str]] = [
        ("2026-11-25", "OPEN"),  # Wed, regular session
        ("2026-11-26", "CLOSED Thanksgiving"),
        ("2026-11-27", "OPEN early-close 13:00 ET"),
        ("2026-11-28", "CLOSED weekend"),
        ("2026-11-29", "CLOSED weekend"),
        ("2026-12-24", "OPEN early-close 13:00 ET"),
        ("2026-12-25", "CLOSED Christmas"),
        ("2026-12-26", "CLOSED weekend"),
        ("2026-01-01", "CLOSED New Year's Day"),
        ("2026-07-03", "CLOSED Independence Day"),
        ("2026-07-06", "OPEN"),  # Monday after observed Independence Day
        ("2027-06-18", "CLOSED Juneteenth"),
        ("2027-07-05", "CLOSED Independence Day"),
        ("2027-11-25", "CLOSED Thanksgiving"),
        ("2027-11-26", "OPEN early-close 13:00 ET"),
        ("2027-12-24", "CLOSED Christmas"),
    ]
    failed = 0
    for iso, expected in cases:
        line, code = status(date.fromisoformat(iso))
        want_code = 0 if expected.startswith("OPEN") else 1
        ok = line == expected and code == want_code
        if not ok:
            failed += 1
            print(f"FAIL {iso}: got {line!r} exit {code}, want {expected!r}", file=sys.stderr)
        else:
            print(f"PASS {iso}: {line}")
    overlap = set(HOLIDAYS) & set(EARLY_CLOSE)
    if overlap:
        failed += 1
        print(f"FAIL holiday/early-close overlap: {sorted(overlap)}", file=sys.stderr)
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="NYSE session check in America/New_York")
    parser.add_argument("--date", help="YYYY-MM-DD to check instead of today in New York")
    parser.add_argument("--selftest", action="store_true", help="Run built-in date cases")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    try:
        d = session_date(args.date)
    except ValueError:
        print("ERROR: --date must be YYYY-MM-DD", file=sys.stderr)
        return 2
    line, code = status(d)
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
