"""Offline tests for pred_log.py: legacy append/score/card, Desk ingest, week table.

No API call, no network. Run:
  python3 -m unittest scripts/tests/test_pred_log.py -v
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(SCRIPTS)]
import pred_log as P  # noqa: E402

# 2026-11-24 is a Tuesday; 11/26 is Thanksgiving (closed); 11/27 is early-close (open).
DAY = "2026-11-24"
NEXT = "2026-11-25"


def write_csv(path: Path, rows: list[tuple[str, float]]) -> None:
    path.write_text(
        "Date,Open,High,Low,Close,Volume\n"
        + "".join(f"{d},{c},{c},{c},{c},1\n" for d, c in rows),
        encoding="utf-8",
    )


def run(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = P.main(argv)
    return code, buf.getvalue()


class PredLogLegacyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "pred-log.jsonl"
        self.data = self.root / "data"
        self.data.mkdir()
        write_csv(self.data / "NVDA.csv", [("2026-11-23", 165.05), ("2026-11-24", 155.38)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_append_score_card_legacy_row_shape(self) -> None:
        code, out = run(
            [
                "append",
                "--date",
                DAY,
                "--ticker",
                "NVDA",
                "--direction",
                "中性",
                "--prior-close",
                "165.05",
                "--premarket",
                "156.50",
                "--asof-et",
                "08:38",
                "--source",
                "kai",
                "--log",
                str(self.log),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("appended NVDA", out)
        row = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(
            set(row),
            {
                "date",
                "ticker",
                "direction",
                "confidence",
                "prior_close",
                "premarket",
                "asof_et",
                "source",
            },
        )
        self.assertNotIn("bot", row)
        self.assertNotIn("kind", row)
        self.assertNotIn("invalidation", row)

        code, out = run(
            [
                "append",
                "--date",
                DAY,
                "--ticker",
                "NVDA",
                "--direction",
                "偏多",
                "--prior-close",
                "165.05",
                "--premarket",
                "156.50",
                "--asof-et",
                "08:38",
                "--source",
                "kai",
                "--log",
                str(self.log),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("no_change: already recorded NVDA", out)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 1)

        code, out = run(
            ["score", "--date", NEXT, "--log", str(self.log), "--data-dir", str(self.data)]
        )
        self.assertEqual(code, 0)
        self.assertIn("1 new", out)
        row = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["direction"], "中性")
        self.assertEqual(row["result"], "miss")
        self.assertEqual(row["close"], 155.38)
        self.assertEqual(row["rule"], "v1")

        code, out = run(
            ["card", "--date", NEXT, "--log", str(self.log), "--data-dir", str(self.data)]
        )
        self.assertEqual(code, 0)
        self.assertIn("昨日预测复盘（规则 v1）：0/1", out)
        self.assertIn("| NVDA | 中性 |", out)
        self.assertIn("未中", out)

        # Re-score must not rewrite the prediction or change the result.
        code, out = run(
            ["score", "--date", NEXT, "--log", str(self.log), "--data-dir", str(self.data)]
        )
        self.assertIn("0 new", out)
        self.assertIn("1 already scored", out)
        again = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(again["direction"], "中性")
        self.assertEqual(again["result"], "miss")

    def test_csv_wins_over_close_flag(self) -> None:
        run(
            [
                "append",
                "--date",
                DAY,
                "--ticker",
                "NVDA",
                "--direction",
                "中性",
                "--prior-close",
                "165.05",
                "--premarket",
                "156.50",
                "--asof-et",
                "08:38",
                "--source",
                "kai",
                "--log",
                str(self.log),
            ]
        )
        run(
            [
                "score",
                "--date",
                NEXT,
                "--log",
                str(self.log),
                "--data-dir",
                str(self.data),
                "--close",
                "NVDA=1.00",
            ]
        )
        row = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["close"], 155.38)

    def test_same_ticker_two_bots_can_coexist(self) -> None:
        for bot in ("kai", "desk"):
            run(
                [
                    "append",
                    "--date",
                    DAY,
                    "--ticker",
                    "NVDA",
                    "--direction",
                    "中性",
                    "--prior-close",
                    "165.05",
                    "--premarket",
                    "156.50",
                    "--asof-et",
                    "08:38",
                    "--source",
                    bot,
                    "--bot",
                    bot,
                    "--kind",
                    "stock",
                    "--invalidation",
                    "跌破 US$149",
                    "--log",
                    str(self.log),
                ]
            )
        rows = [json.loads(l) for l in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["bot"] for r in rows}, {"kai", "desk"})


class PredLogIngestWeekTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.daily = self.root / "daily"
        self.daily.mkdir()
        self.log = self.root / "pred-log.jsonl"
        self.data = self.root / "data"
        self.data.mkdir()
        day = "2026-11-27"
        (self.root / "theses-desk.md").write_text(
            "# theses-desk\n\n"
            "## 2026-11-25\n"
            "- NVDA：偏空｜旧日，不应入库｜反向：—｜失效：站回 US$155｜来源\n\n"
            f"## {day}\n"
            "- NVDA：中性｜跟涨｜反向：听证恶化｜失效：开盘站稳 US$155 转偏多；跌破 US$149 转偏空｜[src](http://x) 06:42 ET\n"
            "- AMD：中性｜跟涨｜反向：走弱｜失效：放量站回 US$413｜[src](http://x) 06:42 ET\n",
            encoding="utf-8",
        )
        (self.daily / f"{day}-desk-stocks.md").write_text(
            f"# {day} 个股盘前\n"
            "## 核心标的判断\n"
            "- **NVDA 中性**：前收 US$149.30；盘前 07:45 ET 报 US$153.27（+2.66%）；失效：应被 theses 覆盖。[Yahoo](http://y) 07:45 ET\n"
            "- **AMD 中性**：前收 US$406.03；盘前 07:45 ET 报 US$424.60。[Yahoo](http://y) 07:45 ET\n"
            "- **MSFT 中性**：前收 US$81.06；盘前 07:47 ET 报 US$81.43；失效：US$78 下破重估。[Yahoo](http://y) 07:47 ET\n",
            encoding="utf-8",
        )
        (self.daily / f"{day}-desk-macro.md").write_text(
            "# 宏观\n"
            "| 项目 | 前收 | 盘前/最新 | 时点 / 来源 |\n"
            "|---|---|---|---|\n"
            "| ES 期货 | 7,195.75 | 7,312.25（+1.62%） | 07:22 ET [Yahoo](http://es) |\n"
            "## 整体判断：neutral（短线偏多）\n"
            "1. 期货反弹。\n"
            "反向情景：加息定价上升\n"
            "失效信号：跌破 7100\n",
            encoding="utf-8",
        )
        (self.daily / f"{day}-desk-brief.md").write_text(
            "**整体判断：偏多，把握：中。**\n"
            "反向情景：简报不应覆盖 macro\n"
            "失效信号：跌破 1\n",
            encoding="utf-8",
        )
        # A decoy file must not be ingested: do not glob *-macro.md.
        (self.daily / f"{day}-macro.md").write_text(
            "## 整体判断：bearish\n失效信号：跌破 1\n",
            encoding="utf-8",
        )
        write_csv(self.data / "NVDA.csv", [("2026-11-25", 149.30), ("2026-11-27", 148.00)])
        write_csv(self.data / "AMD.csv", [("2026-11-25", 406.03), ("2026-11-27", 410.00)])
        write_csv(self.data / "MSFT.csv", [("2026-11-25", 81.06), ("2026-11-27", 81.20)])
        write_csv(self.data / "ES.csv", [("2026-11-25", 7195.75), ("2026-11-27", 7050.00)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ingest_desk_sources_and_dedupe(self) -> None:
        code, out = run(
            [
                "ingest",
                "--date",
                "2026-11-27",
                "--bot",
                "desk",
                "--root",
                str(self.root),
                "--log",
                str(self.log),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("ingested 4 desk rows", out)
        rows = [json.loads(l) for l in self.log.read_text(encoding="utf-8").splitlines()]
        by = {r["ticker"]: r for r in rows}
        self.assertEqual(set(by), {"MACRO", "NVDA", "AMD", "MSFT"})
        self.assertTrue(all(r["bot"] == "desk" for r in rows))
        nvda = by["NVDA"]
        self.assertEqual(nvda["prior_close"], 149.30)
        self.assertEqual(nvda["premarket"], 153.27)
        self.assertIn("跌破 US$149", nvda["invalidation"])
        self.assertNotIn("应被 theses 覆盖", nvda["invalidation"])
        self.assertEqual(by["MACRO"]["direction"], "中性")
        self.assertEqual(by["MACRO"]["kind"], "macro")
        self.assertEqual(by["MACRO"]["prior_close"], 7195.75)
        self.assertEqual(by["MACRO"]["invalidation"], "跌破 7100")
        self.assertEqual(by["MACRO"]["source"], "desk desk-macro.md")
        # Re-ingest is a no-op; desk-brief does not add a second MACRO.
        code, out = run(
            [
                "ingest",
                "--date",
                "2026-11-27",
                "--bot",
                "desk",
                "--root",
                str(self.root),
                "--log",
                str(self.log),
            ]
        )
        self.assertIn("no_change", out)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 4)

    def test_week_outcomes_and_hit_rates(self) -> None:
        run(
            [
                "ingest",
                "--date",
                "2026-11-27",
                "--bot",
                "desk",
                "--root",
                str(self.root),
                "--log",
                str(self.log),
            ]
        )
        # A Sage macro and a Kai stock, plus a legacy no-bot row (readable, 未验证).
        run(
            [
                "append",
                "--date",
                "2026-11-27",
                "--ticker",
                "MACRO",
                "--direction",
                "中性",
                "--prior-close",
                "7195.75",
                "--premarket",
                "7312.25",
                "--asof-et",
                "07:42",
                "--source",
                "sage",
                "--bot",
                "sage",
                "--kind",
                "macro",
                "--invalidation",
                "跌破 7100",
                "--log",
                str(self.log),
            ]
        )
        run(
            [
                "append",
                "--date",
                "2026-11-27",
                "--ticker",
                "NVDA",
                "--direction",
                "中性",
                "--prior-close",
                "149.30",
                "--premarket",
                "153.27",
                "--asof-et",
                "07:45",
                "--source",
                "Kai analyst Yahoo",
                "--bot",
                "kai",
                "--kind",
                "stock",
                "--invalidation",
                "跌破 US$140",
                "--log",
                str(self.log),
            ]
        )
        run(
            [
                "append",
                "--date",
                "2026-11-27",
                "--ticker",
                "QQQ",
                "--direction",
                "中性",
                "--prior-close",
                "633.93",
                "--premarket",
                "652.19",
                "--asof-et",
                "08:45",
                "--source",
                "legacy no bot",
                "--log",
                str(self.log),
            ]
        )
        write_csv(self.data / "QQQ.csv", [("2026-11-25", 633.93), ("2026-11-27", 640.00)])
        run(["score", "--date", "2026-11-30", "--log", str(self.log), "--data-dir", str(self.data)])
        # MACRO close 7050 < 7100 → 失效; NVDA desk close 148 < 149 → 失效;
        # AMD close 410 < 413, 中性涨跌 0.98% ≤ 1.5% → 验证; MSFT 中性 +0.17% but
        # no break of 78 → 验证; Kai NVDA 148 > 140 and 中性 -0.87% → 验证;
        # Sage MACRO 失效; legacy QQQ has no invalidation → 未验证.
        code, out = run(
            ["week", "--date", "2026-11-27", "--log", str(self.log), "--data-dir", str(self.data)]
        )
        self.assertEqual(code, 0)
        self.assertIn("## 本周判断对账（2026-11-23–2026-11-27，规则 v1）", out)
        self.assertIn("| 日期 | Bot | 标的 | 判断 | 结果 | 说明 |", out)
        self.assertIn("| 2026-11-27 | Desk | MACRO | 中性 | 失效 |", out)
        self.assertIn("| 2026-11-27 | Sage | MACRO | 中性 | 失效 |", out)
        self.assertIn("| 2026-11-27 | Desk | NVDA | 中性 | 失效 |", out)
        self.assertIn("| 2026-11-27 | Kai | NVDA | 中性 | 验证 |", out)
        self.assertIn("| 2026-11-27 | Desk | AMD | 中性 | 验证 |", out)
        self.assertIn("| 2026-11-27 | Desk | MSFT | 中性 | 验证 |", out)
        self.assertIn("| 2026-11-27 | 未标明 | QQQ | 中性 | 未验证 |", out)
        self.assertIn("命中率：Sage 0/1；Kai 1/1；Desk 2/4（分母不含未验证）", out)
        # Old row still present and readable.
        legacy = [
            json.loads(l)
            for l in self.log.read_text(encoding="utf-8").splitlines()
            if json.loads(l).get("ticker") == "QQQ"
        ][0]
        self.assertNotIn("bot", legacy)
        self.assertEqual(legacy["direction"], "中性")

    def test_week_empty_log(self) -> None:
        code, out = run(["week", "--date", "2026-11-27", "--log", str(self.root / "missing.jsonl")])
        self.assertEqual(code, 0)
        self.assertIn("no_change: empty log", out)

    def test_macro_uses_es_close_not_filename(self) -> None:
        rec = {
            "date": "2026-11-27",
            "ticker": "MACRO",
            "direction": "中性",
            "confidence": "未给",
            "prior_close": 7195.75,
            "premarket": 7312.25,
            "asof_et": "07:22",
            "source": "sage",
            "bot": "sage",
            "kind": "macro",
            "invalidation": "跌破 7100",
        }
        P.dump_rows(self.log, [rec])
        run(["score", "--date", "2026-11-30", "--log", str(self.log), "--data-dir", str(self.data)])
        row = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["close"], 7050.0)
        self.assertEqual(row["result"], "miss")


class OutcomeHelperTest(unittest.TestCase):
    def test_levels_and_outcomes(self) -> None:
        row = {
            "ticker": "NVDA",
            "direction": "中性",
            "invalidation": "开盘站稳 US$155 转偏多；跌破 US$149 转偏空",
            "close": 148.0,
            "close_chg_pct": -0.0087,
            "result": "hit",
        }
        self.assertEqual(P.week_outcome(row)[0], "失效")
        row["close"] = 150.0
        row["result"] = "hit"
        self.assertEqual(P.week_outcome(row)[0], "验证")
        row["result"] = "miss"
        self.assertEqual(P.week_outcome(row)[0], "未验证")
        row["invalidation"] = "NQ 涨幅收窄至 +1% 内"
        row["result"] = "hit"
        self.assertEqual(P.week_outcome(row)[0], "未验证")
        row["invalidation"] = ""
        self.assertEqual(P.week_outcome(row)[0], "未验证")


if __name__ == "__main__":
    unittest.main()
