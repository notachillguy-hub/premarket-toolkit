"""Tests for check_notes.py using SYNTHETIC example notes in tests/fixtures (not real research data).
Each mutation must flip exactly the named check."""
import contextlib, importlib.util, io, os, re, shutil, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
SCRIPTS = HERE.parent
spec = importlib.util.spec_from_file_location("check_notes", SCRIPTS / "check_notes.py")
cn = importlib.util.module_from_spec(spec); spec.loader.exec_module(cn)
D = "2026-12-04"
NOW = "2026-12-04 09:00"
ACTIONS = ("QQQM=持有; SOXL=清仓@开盘; TQQQ=减仓50%@开盘; NVDA=减仓50%@上US$146.00|下US$143.00; "
           "SQQQ=持有; MSFT=持有; TSLA=减仓50%@开盘; AMD=清仓@开盘")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "daily").mkdir(); (self.tmp / "scripts").mkdir(); (self.tmp / "desk" / "receipts").mkdir(parents=True)
        shutil.copy(FIX / "positions.md", self.tmp / "positions.md")
        shutil.copy(SCRIPTS / "market_open.py", self.tmp / "scripts" / "market_open.py")
        self.macro = (FIX / "desk-macro.md").read_text(encoding="utf-8")
        self.stocks = (FIX / "desk-stocks.md").read_text(encoding="utf-8")
        self.write()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self):
        (self.tmp / "daily" / f"{D}-desk-macro.md").write_text(self.macro)
        (self.tmp / "daily" / f"{D}-desk-stocks.md").write_text(self.stocks)

    def run_check(self, stage="notes", now=NOW, market=False, date=D):
        buf = io.StringIO()
        args = ["--date", date, "--stage", stage, "--root", str(self.tmp), "--now", now]
        if not market:
            args.append("--skip-market")
        with contextlib.redirect_stdout(buf):
            code = cn.main(args)
        fails = [l.split(":")[0][5:] for l in buf.getvalue().splitlines() if l.startswith("FAIL ")]
        return code, fails, buf.getvalue()


class NoCallsLines(Base):
    def test_notes_without_calls_or_actions_fail_parse_checks(self):
        self.macro = re.sub(r"^CALLS:.*$", "", self.macro, flags=re.M)
        self.stocks = re.sub(r"^(CALLS|ACTIONS):.*$", "", self.stocks, flags=re.M)
        self.write()
        code, fails, _ = self.run_check()
        self.assertEqual(code, 1)
        for name in ("macro.CALLS_parse", "stocks.CALLS_parse", "stocks.ACTIONS_parse"):
            self.assertIn(name, fails)


class Pass(Base):
    def test_converted_real_notes_pass(self):
        code, fails, out = self.run_check()
        self.assertEqual((code, fails), (0, []), out)

    def test_market_closed_fails(self):
        code, fails, _ = self.run_check(market=True, date="2026-12-05")
        self.assertIn("market_open", fails)


class Mutations(Base):
    def expect(self, check, **kw):
        self.write()
        code, fails, out = self.run_check(**kw)
        self.assertEqual(code, 1, out)
        self.assertIn(check, fails, out)

    def test_tsla_neutral_at_minus_1_4pct(self):
        self.stocks = self.stocks.replace("TSLA=偏空/低", "TSLA=中性/中"); self.expect("stocks.neutral_rule")

    def test_gap_rule(self):
        self.stocks = self.stocks.replace("NVDA=偏空/高", "NVDA=偏多/高"); self.expect("stocks.gap_rule")

    def test_gap_rule_exception_allowed_with_reason(self):
        self.stocks = self.stocks.replace("NVDA=偏空/高", "NVDA=偏多/低") + "\n逆跳空理由：公司官方回应\n"; self.write()
        self.assertNotIn("stocks.gap_rule", self.run_check()[1])

    def test_missing_core_call(self):
        self.stocks = self.stocks.replace("AMD=偏空/高/468.49/490.43; ", ""); self.expect("stocks.CALLS_complete")

    def test_missing_premarket_number(self):
        self.stocks = self.stocks.replace("MSFT=偏多/中/427.00/420.70", "MSFT=偏多/中"); self.expect("stocks.premarket_prior_present")

    def test_holding_missing_from_actions(self):
        self.stocks = self.stocks.replace("; AMD=清仓@开盘", ""); self.expect("stocks.ACTIONS_coverage")

    def test_bad_action_grammar(self):
        self.stocks = self.stocks.replace("AMD=清仓@开盘", "AMD=清仓@收盘"); self.expect("stocks.ACTIONS_grammar")

    def test_stale_quote(self):
        self.stocks = self.stocks.replace("盘前 07:34 ET US$143.86", "盘前 06:50 ET US$143.86"); self.expect("stocks.quote_fresh")

    def test_unlabeled_dollar(self):
        self.stocks += "\n- 〔推断〕示例 $150 无标签。\n"; self.expect("stocks.money_labels")

    def test_safety_execute(self):
        self.stocks += "\n- 〔推断〕试跑 --execute。\n"; self.expect("stocks.safety_scan")

    def test_safety_webhook(self):
        self.macro += "\n- 〔推断〕https://x/automations/webhook/abc\n"; self.expect("macro.safety_scan")

    def test_wrong_leverage_multiple(self):
        self.stocks += "\n- 〔推断〕SOXL（2x）说明\n"; self.expect("stocks.leverage_multiples")

    def test_unlabeled_bullet(self):
        self.macro += "\n- 没有证据标签的一行\n"; self.expect("macro.evidence_label")

    def test_priced_bullet_without_link(self):
        self.macro += "\n- 〔推断〕US$1 没有来源 07:30 ET\n"; self.expect("macro.source_time")

    def test_single_post_as_fact(self):
        self.stocks += "\n- 〔已确认事实〕博主 @abc 称看多 NVDA\n"; self.expect("stocks.single_post_not_fact")

    def test_missing_levels(self):
        self.stocks = self.stocks.replace("；触发 US$1；昨日价位 已破", "").replace("收复", "x").replace("已破", "y"); self.expect("stocks.levels")

    def test_oversize(self):
        self.macro += "\n" + "- 〔推断〕填充 填充 填充。\n" * 400; self.expect("desk-macro.size")

    def test_missing_file(self):
        (self.tmp / "daily" / f"{D}-desk-stocks.md").unlink(); (self.tmp / "daily" / f"{D}-desk-macro.md").write_text(self.macro)
        code, fails, _ = self.run_check(); self.assertIn("desk-stocks.exists", fails)

    def test_stale_holdings(self):
        self.expect("holdings_age", now="2026-12-06 09:00")

    def test_repeat_action_without_continue_marker(self):
        (self.tmp / "daily" / "2026-12-03-desk-stocks.md").write_text(f"ACTIONS: {ACTIONS}\n"); self.expect("stocks.no_repeat_actions")

    def test_repeat_with_continue_marker_passes(self):
        (self.tmp / "daily" / "2026-12-03-desk-stocks.md").write_text(f"ACTIONS: {ACTIONS}\n")
        for old, new in (("SOXL=清仓@开盘", "SOXL=沿用2"), ("AMD=清仓@开盘", "AMD=沿用2"), ("TQQQ=减仓50%@开盘", "TQQQ=沿用2"),
                         ("TSLA=减仓50%@开盘", "TSLA=沿用2"), ("NVDA=减仓50%@上US$146.00|下US$143.00", "NVDA=沿用2")):
            self.stocks = self.stocks.replace(old, new)
        self.write()
        self.assertNotIn("stocks.no_repeat_actions", self.run_check()[1])

    def test_direction_action_inconsistent(self):
        self.stocks = self.stocks.replace("SOXL=清仓@开盘", "SOXL=持有"); self.expect("stocks.direction_action_consistent")

    def test_direction_action_inconsistent_with_reason_passes(self):
        self.stocks = self.stocks.replace("SOXL=清仓@开盘", "SOXL=持有") + "\n方向与动作不一致的理由：SOXL 示例理由。\n"; self.write()
        self.assertNotIn("stocks.direction_action_consistent", self.run_check()[1])

    def test_header_out_of_window(self):
        self.macro = self.macro.replace("截至 07:38 ET", "截至 08:50 ET"); self.expect("macro.header_window")


class Stages(Base):
    def receipt(self, text="complete\n成本：12 分钟\n"):
        (self.tmp / "desk" / "receipts" / f"{D}-premarket.md").write_text(text)

    def test_receipt_missing(self):
        code, fails, _ = self.run_check("receipt"); self.assertIn("receipt.exists", fails)

    def test_receipt_ok_and_gemini_after(self):
        self.receipt()
        g = self.tmp / "daily" / f"{D}-gemini-macro.json"; g.write_text("{}")
        os.utime(g, (time.time() + 60, time.time() + 60))
        code, fails, out = self.run_check("receipt"); self.assertEqual((code, fails), (0, []), out)

    def test_gemini_before_notes_fails(self):
        self.receipt()
        g = self.tmp / "daily" / f"{D}-gemini-macro.json"; g.write_text("{}")
        os.utime(g, (time.time() - 3600, time.time() - 3600))
        self.assertIn("gemini_after_notes", self.run_check("receipt")[1])

    def test_receipt_too_long_and_no_cost(self):
        self.receipt("complete\n" + "x\n" * 12)
        fails = self.run_check("receipt")[1]
        self.assertIn("receipt.max_10_lines", fails); self.assertIn("receipt.cost_line", fails)

    def test_update_ok(self):
        self.macro += ("\n## 08:35 ET 更新（截至 08:41 ET）\n整体判断：不变。非农 +5 万低于预期 [BLS](https://www.bls.gov/)\n"
                       "CALLS-UPDATE: MACRO=偏空/中/7390/7415.5; QQQ=偏空/中/665/672.16; SMH=偏空/中/455/469.17\n"); self.write()
        code, fails, out = self.run_check("update"); self.assertEqual((code, fails), (0, []), out)

    def test_update_missing_block_or_late(self):
        self.assertIn("update.block", self.run_check("update")[1])
        self.macro += "\n## 08:35 ET 更新（截至 09:30 ET）\n不变 http://x\nCALLS-UPDATE: MACRO=偏空/中/1/1\n"; self.write()
        self.assertIn("update.window", self.run_check("update")[1])


if __name__ == "__main__":
    unittest.main(verbosity=1)
