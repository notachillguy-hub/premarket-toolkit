"""Offline tests for watcher.py prior-close logic.

No API call, no network, no webhook. Run:
  python3 -m unittest scripts/tests/test_watcher.py -v
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(SCRIPTS)]
import watcher as W  # noqa: E402

NY = W.NY


def daily_chart(rows):
    """rows: list of (iso_date, close) or (iso_date, close, volume)."""
    import datetime as dt
    ts, closes, vols = [], [], []
    for row in rows:
        d, c = row[0], row[1]
        v = row[2] if len(row) > 2 else 1_000_000
        ts.append(int(dt.datetime.fromisoformat(d + "T09:30:00").replace(tzinfo=NY).timestamp()))
        closes.append(c)
        vols.append(v)
    return {
        "timestamp": ts,
        "indicators": {"quote": [{"close": closes, "volume": vols}]},
        "meta": {},
    }


def intraday_chart(price, previous_close, chart_previous_close=None, regular_market_price=None):
    import datetime as dt
    t = int(dt.datetime(2026, 11, 30, 8, 45, tzinfo=NY).timestamp())
    return {
        "timestamp": [t],
        "indicators": {"quote": [{"close": [price], "volume": [1000]}]},
        "meta": {
            "previousClose": previous_close,
            "chartPreviousClose": chart_previous_close if chart_previous_close is not None else previous_close,
            "regularMarketPrice": regular_market_price if regular_market_price is not None else price,
            "regularMarketVolume": 1000,
        },
    }


# Thanksgiving 2026 is Thu 11-26 (full close). Fri 11-27 is an early close.
# The next full session is Mon 11-30. Daily bars omit 11-26 and the weekend.
THANKSGIVING_WEEK = [
    ("2026-11-20", 30.88, 10),
    ("2026-11-23", 43.21, 11),
    ("2026-11-24", 32.60, 12),
    ("2026-11-25", 32.02, 13),
    ("2026-11-27", 36.57, 14),  # early close
]


class PriorCloseFromDaily(unittest.TestCase):
    def test_first_full_day_after_holiday_and_early_close(self):
        r = daily_chart(THANKSGIVING_WEEK)
        self.assertAlmostEqual(W.prior_close_from_daily(r, "2026-11-30"), 36.57)

    def test_ignores_partial_bar_for_today(self):
        r = daily_chart(THANKSGIVING_WEEK + [("2026-11-30", 38.71, 15)])
        self.assertAlmostEqual(W.prior_close_from_daily(r, "2026-11-30"), 36.57)

    def test_early_close_day_skips_full_holiday(self):
        r = daily_chart(THANKSGIVING_WEEK)
        self.assertAlmostEqual(W.prior_close_from_daily(r, "2026-11-27"), 32.02)

    def test_regular_session_after_normal_weekend(self):
        r = daily_chart([
            ("2026-11-19", 45.30),
            ("2026-11-20", 30.88),
            # 11-21 Sat, 11-22 Sun omitted
        ])
        self.assertAlmostEqual(W.prior_close_from_daily(r, "2026-11-23"), 30.88)

    def test_day_after_full_holiday_only(self):
        # 2026-01-01 is Thursday New Year's Day; 01-02 is a regular Friday.
        r = daily_chart([
            ("2025-12-30", 10.00),
            ("2025-12-31", 11.50),
            # 2026-01-01 omitted
        ])
        self.assertAlmostEqual(W.prior_close_from_daily(r, "2026-01-02"), 11.50)

    def test_empty_bars_return_none(self):
        self.assertIsNone(W.prior_close_from_daily(daily_chart([]), "2026-11-30"))


class QuoteUsesDailyPriorClose(unittest.TestCase):
    def test_ignores_stale_1d_meta_after_early_close(self):
        # Reproduces the 2026-11-30 Yahoo 1d/5m quirk: both meta previous-close
        # fields stay on the 11-25 full-session close (32.02), not 11-27 (36.57).
        daily = daily_chart(THANKSGIVING_WEEK)
        intra = intraday_chart(38.71, previous_close=32.02, chart_previous_close=32.02,
                               regular_market_price=36.57)

        def fake_chart(sym, cfg, interval="5m", rng="1d"):
            self.assertEqual((interval, rng), ("5m", "1d"))
            return intra

        with patch.object(W, "yahoo_chart", fake_chart):
            q = W.quote("SOXL", {}, today="2026-11-30", daily=daily)
        self.assertAlmostEqual(q["price"], 38.71)
        self.assertAlmostEqual(q["prev"], 36.57)

    def test_explicit_prev_wins(self):
        intra = intraday_chart(38.71, previous_close=32.02)
        with patch.object(W, "yahoo_chart", lambda *a, **k: intra):
            q = W.quote("SOXL", {}, today="2026-11-30", prev=36.57)
        self.assertAlmostEqual(q["prev"], 36.57)

    def test_no_meta_fallback(self):
        intra = intraday_chart(100.0, previous_close=90.0, chart_previous_close=80.0)
        with patch.object(W, "yahoo_chart", lambda *a, **k: intra):
            q = W.quote("NVDA", {})
        self.assertIsNone(q["prev"])

    def test_daily_date_mismatch_is_unreliable(self):
        daily = daily_chart([("2026-11-24", 32.60), ("2026-11-25", 32.02)])
        intra = intraday_chart(38.71, previous_close=32.02)
        with patch.object(W, "yahoo_chart", lambda *a, **k: intra):
            q = W.quote("SOXL", {}, today="2026-11-30", daily=daily)
        self.assertIsNone(q["prev"])


class Nov30Replay(unittest.TestCase):
    """Replay Desk's 11-30 premarket prices against the 11-27 early-close."""

    # Desk checked Yahoo around 08:41-08:49 ET. Official 11-27 daily closes
    # illustrative example prices (synthetic): SOXL 36.57, XYZ 13.37, ABC 18.91.
    CASES = [
        # ticker, premarket, early_close, stale_prev, threshold, should_alert
        ("SOXL", 38.71, 36.57, 32.02, 9.0, False),
        ("XYZ", 12.05, 13.37, 17.2, 3.0, True),
        ("ABC", 19.04, 18.91, 17.59, 3.0, False),
    ]

    def test_percent_and_threshold_with_correct_prior_close(self):
        import datetime as dt
        t = dt.datetime(2026, 11, 30, 8, 45, tzinfo=NY)
        cfg = W.load_json(W.CONFIG, {})
        daily_by = {
            "SOXL": THANKSGIVING_WEEK,
            "XYZ": [("2026-11-24", 17.42), ("2026-11-25", 17.20), ("2026-11-27", 13.37)],
            "ABC": [("2026-11-24", 17.55), ("2026-11-25", 17.59), ("2026-11-27", 18.91)],
        }
        expected_pct = {
            "SOXL": (38.71 / 36.57 - 1) * 100,  # +5.85; below 9% threshold
            "XYZ": (12.05 / 13.37 - 1) * 100,  # about -9.87
            "ABC": (19.04 / 18.91 - 1) * 100,  # about +0.69
        }
        for sym, px, official, stale, thr, should_alert in self.CASES:
            daily = daily_chart(daily_by[sym])
            self.assertAlmostEqual(W.prior_close_from_daily(daily, "2026-11-30"), official)
            intra = intraday_chart(px, previous_close=stale, chart_previous_close=stale,
                                   regular_market_price=official)
            with patch.object(W, "yahoo_chart", lambda *a, **k: intra):
                q = W.quote(sym, cfg, today="2026-11-30", daily=daily)
            self.assertAlmostEqual(q["prev"], official)
            pct = (q["price"] / q["prev"] - 1) * 100
            self.assertAlmostEqual(pct, expected_pct[sym], places=2)
            # stale meta would have exaggerated the move
            stale_pct = (px / stale - 1) * 100
            self.assertGreater(abs(stale_pct), abs(pct))
            hits = W.price_hits(sym, q, cfg, t, avg_vol=None)
            move = [h for h in hits if h["kind"] == "move"]
            if should_alert:
                self.assertTrue(move, f"{sym} should still alert at {pct:.2f}% vs {thr}%")
            else:
                self.assertFalse(move, f"{sym} should be below threshold at {pct:.2f}% vs {thr}%")


class DailyStatsCache(unittest.TestCase):
    def test_reuses_one_fetch_for_volume_and_prior_close(self):
        r = daily_chart(THANKSGIVING_WEEK)
        calls = {"n": 0}

        def fake_chart(sym, cfg, interval="5m", rng="1d"):
            calls["n"] += 1
            self.assertEqual((interval, rng), ("1d", "2mo"))
            return r

        cache = {}
        with patch.object(W, "yahoo_chart", fake_chart):
            avg1, prev1, reason1 = W.daily_stats("SOXL", {}, cache, "2026-11-30")
            avg2, prev2, reason2 = W.daily_stats("SOXL", {}, cache, "2026-11-30")
        self.assertEqual(calls["n"], 1)
        self.assertAlmostEqual(prev1, 36.57)
        self.assertIsNone(reason1)
        self.assertEqual((avg1, prev1, reason1), (avg2, prev2, reason2))
        # volume still excludes today and averages the last 20 (here, all 5)
        self.assertAlmostEqual(avg1, (10 + 11 + 12 + 13 + 14) / 5)



class DailyStatsReliability(unittest.TestCase):
    def test_normal_previous_trading_day(self):
        with patch.object(W, "yahoo_chart", lambda *a, **k: daily_chart(THANKSGIVING_WEEK)):
            avg, prev, reason = W.daily_stats("SOXL", {}, {}, "2026-11-30")
        self.assertAlmostEqual(prev, 36.57)
        self.assertIsNone(reason)
        self.assertIsNotNone(avg)

    def test_date_mismatch_is_unreliable_and_not_cached(self):
        stale = daily_chart([("2026-11-24", 32.60, 12), ("2026-11-25", 32.02, 13)])
        cache = {}
        with patch.object(W, "yahoo_chart", lambda *a, **k: stale):
            avg, prev, reason = W.daily_stats("SOXL", {}, cache, "2026-11-30")
        self.assertIsNone(prev)
        self.assertIn("2026-11-25", reason)
        self.assertIn("2026-11-27", reason)
        self.assertFalse(any(k.endswith("|prev") for k in cache))

    def test_daily_fetch_failure(self):
        def boom(*a, **k):
            raise TimeoutError("yahoo down")
        with patch.object(W, "yahoo_chart", boom):
            avg, prev, reason = W.daily_stats("SOXL", {}, {}, "2026-11-30")
        self.assertIsNone(prev)
        self.assertIsNone(avg)
        self.assertIn("daily fetch failed: TimeoutError", reason)


class NotePrevMiss(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        state = os.path.join(root, "state")
        os.makedirs(state)
        self.patches = [
            patch.object(W, "ROOT", root),
            patch.object(W, "STATE", state),
            patch.object(W, "LOGS", os.path.join(root, "logs")),
            patch.object(W, "DRY", False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.t = dt.datetime(2026, 11, 30, 8, 0, tzinfo=NY)
        self.cfg = {"trial": True}
        self.logs = []
        log_p = patch.object(W, "log", self.logs.append)
        log_p.start()
        self.addCleanup(log_p.stop)

    def test_logs_once_flags_on_third_no_wake(self):
        st = {"date": "2026-11-30", "keys": {}, "nowake_logged": [], "wakes": 1, "prev_miss": {}}
        reason = "daily fetch failed: TimeoutError"
        for _ in range(5):
            W.note_prev_miss(st, "SOXL", reason, self.t, self.cfg)
        first_logs = [m for m in self.logs if m.startswith("prior close unavailable: SOXL")]
        flag_logs = [m for m in self.logs if m.startswith("prior close flagged for Desk:")]
        self.assertEqual(len(first_logs), 1)
        self.assertEqual(len(flag_logs), 1)
        self.assertEqual(st["wakes"], 1)  # unchanged
        self.assertEqual(st["prev_miss"]["SOXL"]["streak"], 5)
        self.assertTrue(st["prev_miss"]["SOXL"]["flagged"])
        key = "2026-11-30|SOXL|prev_miss|unavailable"
        self.assertIn(key, st["nowake_logged"])
        self.assertIn(key, st["keys"])
        alerts = Path(W.ROOT, "alerts-desk.md").read_text(encoding="utf-8")
        self.assertIn("SOXL", alerts)
        self.assertIn("prior close unavailable", alerts)
        self.assertIn(key, alerts)


class IsolatedCycle(unittest.TestCase):
    """cycle(): daily failure, date mismatch, and a normal alert — no network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "state").mkdir()
        self.t = dt.datetime(2026, 11, 30, 8, 0, tzinfo=NY)
        st = {
            "date": "2026-11-30", "keys": {}, "cooldown": {}, "wakes": 0,
            "nowake_logged": [], "last_news": self.t.isoformat(),
            "digest_sent": False, "prev_miss": {},
        }
        (root / "state" / "state.json").write_text(__import__("json").dumps(st), encoding="utf-8")
        self.cfg = W.load_json(W.CONFIG, {})
        self.logs = []
        self.webhook_calls = []
        self.patches = [
            patch.object(W, "ROOT", str(root)),
            patch.object(W, "STATE", str(root / "state")),
            patch.object(W, "LOGS", str(root / "logs")),
            patch.object(W, "QUEUE", str(root / "state" / "digest-queue.json")),
            patch.object(W, "DRY", False),
            patch.object(W, "universe", lambda cfg: (["SOXL"], set(), {"SOXL"})),
            patch.object(W, "now_et", lambda: self.t),
            patch.object(W, "read_file", lambda name: ""),
            patch.object(W, "log", self.logs.append),
            patch.object(W, "post_webhook", lambda payload: self.webhook_calls.append(payload) or 200),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.root = root

    def _chart(self, daily, intra):
        vix_daily = daily_chart([("2026-11-27", 20.0)])
        vix_intra = intraday_chart(20.0, previous_close=20.0)
        def fake(sym, cfg, interval="5m", rng="1d"):
            if sym == "^VIX":
                return vix_daily if interval == "1d" else vix_intra
            if interval == "1d":
                return daily
            return intra
        return fake

    def test_daily_fetch_failure_skips_alert_and_logs_once(self):
        def boom(*a, **k):
            raise TimeoutError("yahoo down")
        with patch.object(W, "yahoo_chart", boom):
            new1 = W.cycle(self.cfg)
            new2 = W.cycle(self.cfg)
        self.assertEqual(new1, [])
        self.assertEqual(new2, [])
        self.assertEqual(self.webhook_calls, [])
        miss_logs = [m for m in self.logs if "prior close unavailable: SOXL" in m]
        self.assertEqual(len(miss_logs), 1)
        self.assertTrue(any("daily fetch failed: TimeoutError" in m for m in miss_logs))

    def test_date_mismatch_skips_alert(self):
        stale = daily_chart([("2026-11-25", 32.02)])
        intra = intraday_chart(40.30, previous_close=32.02)  # would alert vs stale 32.02
        with patch.object(W, "yahoo_chart", self._chart(stale, intra)):
            new = W.cycle(self.cfg)
        self.assertEqual(new, [])
        self.assertEqual(self.webhook_calls, [])
        miss_logs = [m for m in self.logs if "prior close unavailable: SOXL" in m]
        self.assertEqual(len(miss_logs), 1)
        self.assertTrue(any("2026-11-25" in m and "2026-11-27" in m for m in miss_logs))

    def test_normal_prior_close_still_alerts(self):
        # 40.30 vs 36.57 = +10.20%, above SOXL 9% threshold
        intra = intraday_chart(40.30, previous_close=32.02, regular_market_price=36.57)
        with patch.object(W, "yahoo_chart", self._chart(daily_chart(THANKSGIVING_WEEK), intra)):
            new = W.cycle(self.cfg)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["ticker"], "SOXL")
        self.assertEqual(new[0]["kind"], "move")
        self.assertAlmostEqual(new[0]["prev_close_usd"], 36.57)
        self.assertAlmostEqual(new[0]["pct"], (40.30 / 36.57 - 1) * 100, places=2)
        # 08:00 ET is before the immediate window, so this is queued, not woken
        self.assertEqual(self.webhook_calls, [])
        q = W.load_json(W.QUEUE, {})
        self.assertEqual(q["hits"][0]["key"], new[0]["key"])

    def test_three_consecutive_misses_flag_for_desk_without_wake(self):
        def boom(*a, **k):
            raise TimeoutError("yahoo down")
        with patch.object(W, "yahoo_chart", boom):
            for _ in range(3):
                W.cycle(self.cfg)
        self.assertEqual(self.webhook_calls, [])
        st = W.load_json(os.path.join(W.STATE, "state.json"), {})
        self.assertEqual(st["wakes"], 0)
        key = "2026-11-30|SOXL|prev_miss|unavailable"
        self.assertIn(key, st["nowake_logged"])
        self.assertIn(key, st["keys"])
        alerts = (self.root / "alerts-desk.md").read_text(encoding="utf-8")
        self.assertIn(key, alerts)
        self.assertEqual(sum(1 for m in self.logs if "prior close unavailable: SOXL" in m), 1)
        self.assertEqual(sum(1 for m in self.logs if "prior close flagged for Desk: 2026-11-30|SOXL|" in m), 1)
        # VIX uses the same daily fetch and is flagged separately, still no wake
        self.assertIn("2026-11-30|^VIX|prev_miss|unavailable", st["keys"])


if __name__ == "__main__":
    unittest.main()
