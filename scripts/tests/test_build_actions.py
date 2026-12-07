"""build_actions.py on the SYNTHETIC example fixtures (no real notes, no real holdings)."""
import importlib.util, json, shutil, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
spec = importlib.util.spec_from_file_location("build_actions", HERE.parent / "build_actions.py")
ba = importlib.util.module_from_spec(spec); spec.loader.exec_module(ba)
D = "2026-12-04"


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "daily").mkdir()
        shutil.copy(FIX / "positions.md", self.tmp / "positions.md")
        shutil.copy(FIX / "desk-macro.md", self.tmp / "daily" / f"{D}-desk-macro.md")
        shutil.copy(FIX / "desk-stocks.md", self.tmp / "daily" / f"{D}-desk-stocks.md")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_builds_actions_json(self):
        self.assertEqual(ba.main(["--date", D, "--root", str(self.tmp)]), 0)
        out = json.loads((self.tmp / "daily" / "actions" / f"{D}-actions.json").read_text(encoding="utf-8"))
        self.assertEqual(out["directions"]["desk"]["NVDA"], "偏空")
        self.assertEqual(out["directions"]["desk"]["MSFT"], "偏多")
        self.assertEqual(out["qty"]["NVDA"], 1.0)
        self.assertEqual(out["actions"]["desk"]["SOXL"]["kind"], "open")
        self.assertNotIn("SQQQ", out["actions"]["desk"])  # holds are not emitted
        self.assertEqual(out["actions"]["desk"]["TQQQ"]["frac"], 0.5)

    def test_no_notes_is_no_change(self):
        empty = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, empty, True)
        (empty / "daily").mkdir()
        self.assertEqual(ba.main(["--date", D, "--root", str(empty)]), 0)


if __name__ == "__main__":
    unittest.main()
