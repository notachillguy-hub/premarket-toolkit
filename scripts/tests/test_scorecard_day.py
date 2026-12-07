"""Daily mode of scorecard.py (上一交易日复盘) on a synthetic cache; no network."""
import contextlib, importlib.util, io, json, tempfile, unittest
from pathlib import Path
H = Path(__file__).resolve().parent
s = importlib.util.spec_from_file_location("sc", H.parent / "scorecard.py"); sc = importlib.util.module_from_spec(s); s.loader.exec_module(sc)
B = lambda o, h, l, c: {"o": o, "h": h, "l": l, "c": c}


class T(unittest.TestCase):
    def run_day(self, d, cache):
        tmp = Path(tempfile.mkdtemp())
        (tmp / f"{d['date']}-actions.json").write_text(json.dumps(d, ensure_ascii=False))
        (tmp / "prices-cache.json").write_text(json.dumps(cache))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sc.main(["--dir", str(tmp), "--day", d["date"]])
        return buf.getvalue()

    def test_block(self):
        cache = {"MYR=X": {"2026-12-03": B(4.2, 4.2, 4.2, 4.2), "2026-12-04": B(4.2, 4.2, 4.2, 4.2)},
                 "NVDA": {"2026-12-03": B(150, 151, 149, 150), "2026-12-04": B(146, 147, 140, 141)},
                 "MSFT": {"2026-12-03": B(85, 85, 85, 85), "2026-12-04": B(86, 87, 85.5, 86)}}
        d = {"date": "2026-12-04", "qty": {"NVDA": 2, "MSFT": 1},
             "directions": {"desk": {"NVDA": "偏空", "MSFT": "偏空"}, "gemini": {"NVDA": "偏多", "MSFT": "偏多"}},
             "actions": {"desk": {"NVDA": {"kind": "open", "frac": 1.0}},
                         "gemini": {"NVDA": {"kind": "auto", "frac": 0.5, "level": 155.0}}},
             "premarket": {"NVDA": -3.0, "MSFT": 0.5}}
        out = self.run_day(d, cache)
        self.assertIn("上一交易日复盘（2026-12-04，USD/MYR 4.2000）", out)
        # hold: NVDA 2*(141-150)=-18, MSFT +1 -> -17; desk sells NVDA at open 146: 2*(146-150)=-8 -> rel +10
        self.assertIn("全持有当日：US$-17.00（RM -71.40）", out)
        self.assertIn("| Desk | 1/2 | +10.00 | +42.00 | MSFT 偏空，实际 +1.18% |", out)
        # gemini limit 155 never reached -> equals hold
        self.assertIn("| Gemini | 1/2 | +0.00 | +0.00 | NVDA 偏多，实际 -6.00% |", out)
        self.assertIn("| 基线（跳空规则） | 2/2 | +0.00（不动持仓，等于全持有）", out)

    def test_auto_kind(self):
        bar = B(100, 103, 97, 99)
        self.assertEqual(sc.sim(1, bar, 100, {"kind": "auto", "frac": 1, "level": 102})[1], True)   # limit filled
        self.assertEqual(sc.sim(1, bar, 100, {"kind": "auto", "frac": 1, "level": 96})[1], False)   # stop not hit
        self.assertEqual(sc.sim(1, bar, 100, {"kind": "auto", "frac": 1, "level": 100.05})[0], 0.0)  # open

    def test_missing_file(self):
        tmp = Path(tempfile.mkdtemp()); buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sc.main(["--dir", str(tmp), "--day", "2026-12-04"])
        self.assertIn("未获取", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
