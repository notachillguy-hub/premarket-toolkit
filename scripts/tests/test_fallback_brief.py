import importlib.util, json, unittest
from pathlib import Path
H = Path(__file__).resolve().parent
s = importlib.util.spec_from_file_location("fb", H.parent / "fallback_brief.py"); fb = importlib.util.module_from_spec(s); s.loader.exec_module(fb)

class T(unittest.TestCase):
    def test_1204_fixture(self):
        q = json.loads((H / "fixtures" / "quotes-2026-12-04.json").read_text())
        t = fb.build("2026-12-04", q, ["NVDA", "MSFT"])
        for lab, want in {"MACRO（ES）": "偏空", "NQ": "偏空", "QQQ": "偏空", "SMH": "偏空", "NVDA": "偏空", "AMD": "偏空", "TSLA": "偏空", "MSFT": "偏多"}.items():
            row = [l for l in t.splitlines() if l.startswith(f"| {lab} |")][0]
            self.assertIn(f"| {want} |", row, row)
        self.assertIn("非 Desk 判断", t); self.assertIn("持有: NVDA, MSFT", t)
    def test_boundaries(self):
        self.assertEqual(fb.baseline("QQQ", 100.99, 100)[0], "中性")
        self.assertEqual(fb.baseline("QQQ", 101.0, 100)[0], "偏多")
        self.assertEqual(fb.baseline("MACRO", 99.5, 100)[0], "偏空")
        self.assertEqual(fb.baseline("MACRO", 99.6, 100)[0], "中性")
    def test_unavailable_is_unjudged(self):
        self.assertEqual(fb.baseline("NVDA", None, 150)[0], "无法判断")
        self.assertEqual(fb.baseline("NVDA", 150, None)[0], "无法判断")
if __name__ == "__main__": unittest.main()
