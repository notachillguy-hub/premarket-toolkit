#!/usr/bin/env python3
"""check_notes.py: fail-closed checks for Desk's pre-market notes .

Usage:
  python3 scripts/check_notes.py --date YYYY-MM-DD [--stage notes|update|receipt] [--root DIR]
         [--now "YYYY-MM-DD HH:MM"] [--skip-market] [--json]

Stages: notes   desk-macro.md + desk-stocks.md (run by Desk before it writes the receipt)
        update  the 08:35 ET supplement block (tier-1 data days)
        receipt notes + receipt + Gemini-order check (run by the `ai` routine at 08:25 ET)
Every check prints `PASS|FAIL name: detail`. A missing file, an unparseable line or a missing
number is a FAIL (fail-closed). Exit code 1 if anything failed, 0 only when all passed.
Stdlib only; reads files under --root (default $TEAM_ROOT or the repo root); never writes; no network.
"""
from __future__ import annotations
import argparse, datetime as dt, json, os, re, subprocess, sys
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
MYT = ZoneInfo("Asia/Kuala_Lumpur")
ROOT = Path(os.environ.get("TEAM_ROOT") or Path(__file__).resolve().parent.parent)
# Example product map and core lists. Override with a JSON file via CHECK_NOTES_CONFIG:
#   {"lev": {"SOXL": 3}, "under": {"SOXL": "SMH"}, "core_stocks": ["NVDA"], "core_macro": ["MACRO", "QQQ"]}
LEV = {"SOXL": 3, "TQQQ": 3, "SQQQ": -3}
UNDER = {"SOXL": "SMH", "TQQQ": "QQQ", "SQQQ": "QQQ"}
CORE_STOCKS = ["NVDA", "AMD", "TSLA", "MSFT"]
CORE_MACRO = ["MACRO", "QQQ", "SMH"]
_cfg_path = os.environ.get("CHECK_NOTES_CONFIG")
if _cfg_path:
    _cfg = json.loads(Path(_cfg_path).read_text(encoding="utf-8"))
    LEV = _cfg.get("lev", LEV)
    UNDER = _cfg.get("under", UNDER)
    CORE_STOCKS = _cfg.get("core_stocks", CORE_STOCKS)
    CORE_MACRO = _cfg.get("core_macro", CORE_MACRO)
DIRS = ("偏多", "偏空", "中性")
CONF = ("高", "中", "低")
LABELS = ("〔已确认事实〕", "〔市场观点〕", "〔推断〕", "〔未证实传闻〕")
STATUS = ("已破", "收复", "未触及")
MAX_MACRO, MAX_STOCKS = 4608, 5632
FRESH_MIN = 20
GAP_DEFAULT, GAP_MACRO, NEUTRAL_DEFAULT, NEUTRAL_MACRO = 0.010, 0.005, 0.005, 0.003
ACTION_RE = re.compile(r"^(清仓@开盘|减仓(\d+(\.\d+)?%)?@开盘|减仓(\d+(\.\d+)?%)?@(上US\$[\d,.]+(\|下US\$[\d,.]+)?|下US\$[\d,.]+)|持有|沿用\d+|无法判断)$")
SAFETY = [
    (r"--execute", "--execute"),
    (r"acc_id\s*[:=]\s*[\w\-]{3,}", "acc_id value"), (r"AIza[0-9A-Za-z_\-]{20,}", "Google API key"),
    (r"sk-[A-Za-z0-9]{20,}", "secret key"), (r"GEMINI_API_KEY\s*=\s*\S+", "GEMINI_API_KEY value"),
    (r"automations/webhook/", "webhook URL"), (r"(账号|账户号|account\s*(no|number))\s*[:：]?\s*\d{6,}", "account number"),
]


class R:
    def __init__(self):
        self.rows: list[tuple[bool, str, str]] = []

    def add(self, ok: bool, name: str, detail: str = ""):
        if ok and detail.startswith(("needs", "no ")):
            detail = "ok"
        self.rows.append((bool(ok), name, detail))

    @property
    def failed(self):
        return [r for r in self.rows if not r[0]]


def read(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


def hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def parse_calls(text: str) -> tuple[dict | None, list[str]]:
    """Last CALLS: line -> {ticker: dict}; second value = list of parse problems."""
    m = None
    for m in re.finditer(r"^CALLS(?:-UPDATE)?:\s*(.+)$", text, re.M):
        pass
    if not m:
        return None, ["no CALLS line"]
    out, probs = {}, []
    for part in m.group(1).split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            probs.append(f"bad item '{part[:20]}'")
            continue
        t, rest = part.split("=", 1)
        f = [x.strip() for x in rest.split("/")]
        rec = {"dir": f[0], "conf": f[1] if len(f) > 1 else "", "pre": None, "prior": None}
        if len(f) >= 4:
            try:
                rec["pre"], rec["prior"] = float(f[2].replace(",", "")), float(f[3].replace(",", ""))
            except ValueError:
                probs.append(f"{t.strip()}: bad numbers")
        out[t.strip().upper()] = rec
    return out, probs


def parse_actions(text: str):
    m = None
    for m in re.finditer(r"^ACTIONS(?:-UPDATE)?:\s*(.+)$", text, re.M):
        pass
    if not m:
        return None
    out = {}
    for part in m.group(1).split(";"):
        part = part.strip()
        if "=" in part:
            t, b = part.split("=", 1)
            out[t.strip().upper().replace("US.", "")] = b.strip()
    return out


def us_holdings(pos_text: str) -> list[str]:
    return [m.group(1) for line in pos_text.splitlines()
            if (m := re.match(r"\|\s*US\.([A-Z.]+)\b[^|]*\|\s*[\d.]+\s*\|", line))]


def section(text: str, head: str) -> str:
    m = re.search(rf"^##\s*{re.escape(head)}[^\n]*\n(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def bullets(text: str, ticker: str):
    return [l for l in text.splitlines() if re.match(rf"\s*-\s*\*\*{ticker}\b", l)]


def check_files(r: R, root: Path, date: str, stage: str, skip_market: bool):
    macro_cap = MAX_MACRO + (1536 if stage == "update" else 0)   # the 08:35 block may add about 1.5 KB
    if not skip_market:
        try:
            out = subprocess.run([sys.executable, str(root / "scripts" / "market_open.py"), "--date", date],
                                 capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:  # fail-closed
            out = f"error {type(e).__name__}"
        r.add(out.startswith("OPEN"), "market_open", out[:40])
    daily = root / "daily"
    texts = {}
    for key, name, cap in (("macro", "desk-macro", macro_cap), ("stocks", "desk-stocks", MAX_STOCKS)):
        p = daily / f"{date}-{name}.md"
        t = read(p)
        texts[key] = t
        r.add(t is not None, f"{name}.exists", str(p.name))
        if t is not None:
            n = len(t.encode())
            r.add(n <= cap, f"{name}.size", f"{n} B (max {cap})")
    return texts


def check_fresh(r: R, name: str, text: str, lo: str, hi: str):
    m = re.search(r"截至\s*(\d{1,2}:\d{2})\s*ET", text)
    if not m:
        r.add(False, f"{name}.header_time", "no 截至 HH:MM ET")
        return
    h = hm(m.group(1))
    okh = hm(lo) <= h <= hm(hi)
    r.add(okh, f"{name}.header_window", f"{m.group(1)} ET" + ("" if okh else f" not in {lo}-{hi}"))
    stale = []
    pre = section(text, "盘前一览")
    pairs = []
    for line in pre.splitlines():
        if re.match(r"\s*\|", line) and "USD/MYR" not in line and "BNM" not in line:
            pairs += [q for q in re.findall(r"(?<!\d-)(?<!\d{2}-\d{2} )(\d{2}:\d{2})\s*ET", line)]
    for line in text.splitlines():
        if re.match(r"\s*-\s*\*\*", line):
            pairs += re.findall(r"(?:盘前|最新|期货)\s*(\d{2}:\d{2})\s*ET", line)
    for q in pairs:
        t = hm(q)
        if t > h or h - t > FRESH_MIN:
            stale.append(f"{q} (header {m.group(1)})")
    r.add(not stale, f"{name}.quote_fresh", "; ".join(stale[:3]) if stale else f"all within {FRESH_MIN} min")


def check_calls(r: R, name: str, text: str, need: list[str], stage_update=False) -> dict | None:
    calls, probs = parse_calls(text)
    r.add(calls is not None and not probs, f"{name}.CALLS_parse", "; ".join(probs) or "ok")
    if not calls:
        return calls
    miss = [t for t in need if t not in calls]
    r.add(not miss, f"{name}.CALLS_complete", "missing " + ",".join(miss) if miss else "all present")
    bad, gapv, neutv, nonum = [], [], [], []
    for t, c in calls.items():
        if c["dir"] not in DIRS or c["conf"] not in CONF:
            bad.append(t)
        if c["pre"] is None or c["prior"] in (None, 0):
            nonum.append(t)
            continue
        gap = c["pre"] / c["prior"] - 1
        th = GAP_MACRO if t == "MACRO" else GAP_DEFAULT
        nth = NEUTRAL_MACRO if t == "MACRO" else NEUTRAL_DEFAULT
        if abs(gap) >= th:
            want = "偏多" if gap > 0 else "偏空"
            if c["dir"] != want and not (c["conf"] == "低" and "逆跳空理由" in text):
                gapv.append(f"{t} {gap:+.2%} vs {c['dir']}/{c['conf']}")
        if c["dir"] == "中性" and (abs(gap) >= nth or "中性理由" not in text):
            neutv.append(f"{t} {gap:+.2%}")
    r.add(not bad, f"{name}.direction_conf_valid", ",".join(bad) or "ok")
    r.add(not nonum, f"{name}.premarket_prior_present", ",".join(nonum) or "ok")
    r.add(not gapv, f"{name}.gap_rule", "; ".join(gapv) or "ok")
    r.add(not neutv, f"{name}.neutral_rule", "; ".join(neutv) or "ok")
    return calls


def check_levels(r: R, name: str, text: str, tickers: list[str]):
    bad = []
    for t in tickers:
        bl = bullets(text, t)
        if not bl and t == "MACRO":
            bl = [l for l in text.splitlines() if "整体判断" in l or l.startswith(("反向情景", "失效信号"))]
        ok = bool(bl) and any(w in "".join(bl) for w in ("触发",)) and "失效" in "".join(bl) and any(s in "".join(bl) for s in STATUS)
        if t == "MACRO":
            blk = section(text, "整体判断") + "".join(bl)
            ok = "触发" in blk and "失效" in blk and any(s in blk for s in STATUS)
        if not ok:
            bad.append(t)
    r.add(not bad, f"{name}.levels", ("trigger/invalidation/status missing: " + ",".join(bad)) if bad else "ok")


def check_text_rules(r: R, name: str, text: str):
    nolab = [l.strip()[:40] for l in text.splitlines() if re.match(r"\s*-\s", l) and not any(x in l for x in LABELS)
             and not l.strip().startswith(("- 做空研报", "- 卖方"))]
    r.add(not nolab, f"{name}.evidence_label", f"{len(nolab)} bullets without label" if nolab else "ok")
    nosrc = [l.strip()[:40] for l in text.splitlines() if re.match(r"\s*-\s", l) and "US$" in l
             and not ("http" in l and re.search(r"\d{2}:\d{2}\s*ET", l))]
    r.add(not nosrc, f"{name}.source_time", f"{len(nosrc)} priced bullets lack link or HH:MM ET" if nosrc else "ok")
    single = []
    for seg in re.findall(r"〔已确认事实〕([^〔\n]*)", text):
        if re.search(r"(推文|帖子|博主|@\w+|tweet)", seg) and "http" not in seg:
            single.append(seg[:30])
    r.add(not single, f"{name}.single_post_not_fact", "; ".join(single) or "ok")
    money = re.findall(r"(?<![A-Za-z])\$\s?\d[\d,.]*", text)
    r.add(not money, f"{name}.money_labels", f"unlabeled $ amounts: {money[:3]}" if money else "ok")
    hits = [lab for pat, lab in SAFETY if re.search(pat, text)]
    r.add(not hits, f"{name}.safety_scan", ",".join(hits) or "clean")
    wrong = []
    for t, L in LEV.items():
        for line in text.splitlines():
            if re.search(rf"\b{t}\b", line):
                for m in re.finditer(rf"\b{t}\b[^\n|]{{0,25}}?([+-]?)(\d)\s*[xX×倍]", line):
                    if int(m.group(2)) != abs(L) or (L < 0 and m.group(1) == "+"):
                        wrong.append(f"{t} {m.group(1)}{m.group(2)}x")
    r.add(not wrong, f"{name}.leverage_multiples", ",".join(wrong) or "ok")


def check_actions(r: R, root: Path, date: str, text: str, calls_all: dict, now: dt.datetime):
    acts = parse_actions(text)
    r.add(acts is not None, "stocks.ACTIONS_parse", "ok" if acts else "no ACTIONS line")
    if acts is None:
        return
    badg = [f"{t}={b}" for t, b in acts.items() if not ACTION_RE.match(b)]
    r.add(not badg, "stocks.ACTIONS_grammar", "; ".join(badg[:3]) or "ok")
    pos = read(root / "positions.md")
    if pos is None:
        r.add(False, "positions.exists", "positions.md unreadable")
        return
    held = us_holdings(pos)
    miss = [t for t in held if t not in acts]
    extra = [t for t in acts if t not in held]
    r.add(held and not miss and not extra, "stocks.ACTIONS_coverage",
          f"holdings {len(held)}; missing {miss}; not held {extra}" if (miss or extra or not held) else f"{len(held)} holdings covered")
    # holdings age
    m = re.search(r"Updated:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", pos)
    upd = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=MYT) if m else None
    pc = re.search(r"只读持仓[^\n]{0,20}?\d{2}:\d{2}\s*MYT[（(](\d{2}:\d{2})\s*ET", text)
    if pc:
        d = dt.date.fromisoformat(date)
        t = dt.time(*map(int, pc.group(1).split(":")))
        cand = dt.datetime.combine(d, t, NY)
        upd = max(upd, cand) if upd else cand
    if upd is None:
        r.add(False, "holdings_age", "no Updated time and no PC read time")
    else:
        age = (now - upd).total_seconds() / 3600
        stale = age > 24
        only_hold = all(b.startswith(("持有", "沿用", "无法判断")) for b in acts.values())
        r.add((not stale) or ("陈旧" in text and only_hold), "holdings_age", f"{age:.1f} h" + (" (stale: need 陈旧 and hold-only)" if stale else ""))
    # no repeats vs previous desk-stocks
    prev = sorted((root / "daily").glob("*-desk-stocks.md"))
    prev = [p for p in prev if p.name[:10] < date]
    rep = []
    if prev:
        pa = parse_actions(prev[-1].read_text(encoding="utf-8")) or {}
        for t, b in acts.items():
            if b == pa.get(t) and b.startswith(("清仓", "减仓")):
                rep.append(t)
    r.add(not rep, "stocks.no_repeat_actions", ("same as previous day without 沿用N: " + ",".join(rep)) if rep else ("ok" if prev else "no previous note (skipped)"))
    # direction-action consistency for leveraged ETFs
    inc = []
    for t, L in LEV.items():
        und = UNDER[t]
        d = (calls_all.get(und) or {}).get("dir")
        b = acts.get(t, "")
        if not d or t not in acts:
            continue
        bad = (L > 0 and ((d == "偏空" and b.startswith("持有")) or (d == "偏多" and b.startswith("清仓")))) or \
              (L < 0 and ((d == "偏多" and b.startswith("持有")) or (d == "偏空" and b.startswith("清仓"))))
        if bad and "方向与动作不一致" not in text:
            inc.append(f"{t} {b} vs {und} {d}")
    r.add(not inc, "stocks.direction_action_consistent", "; ".join(inc) or "ok")
    holdsec = section(text, "持仓动作")
    r.add("http" in holdsec + text[-600:] and re.search(r"\d{2}:\d{2}\s*ET", holdsec + text[-600:]) is not None,
          "stocks.holdings_source_time", "link and ET time near the holdings table")


def check_receipt(r: R, root: Path, date: str):
    p = root / "desk" / "receipts" / f"{date}-premarket.md"
    t = read(p)
    r.add(t is not None, "receipt.exists", p.name)
    if t is None:
        return
    lines = [l for l in t.splitlines() if l.strip()]
    r.add(len(lines) <= 10, "receipt.max_10_lines", f"{len(lines)} lines")
    r.add(re.search(r"\bcomplete\b|完成", t) is not None and "no_change" not in t, "receipt.complete", "needs 'complete'")
    r.add(re.search(r"成本", t) is not None, "receipt.cost_line", "needs a 成本 line")
    notes = [root / "daily" / f"{date}-desk-macro.md", root / "daily" / f"{date}-desk-stocks.md"]
    gem = [root / "daily" / f"{date}-gemini-macro.json", root / "daily" / f"{date}-leveraged-gemini.json"]
    nm = max((x.stat().st_mtime for x in notes if x.exists()), default=0)
    early = [g.name for g in gem if g.exists() and g.stat().st_mtime < nm]
    r.add(not early, "gemini_after_notes", ("Gemini file older than Desk notes: " + ",".join(early)) if early else "ok")


def check_update(r: R, text: str | None):
    if text is None:
        r.add(False, "update.exists", "desk-macro.md missing")
        return
    m = re.search(r"^##\s*08:35 ET 更新[^\n]*", text, re.M)
    r.add(m is not None, "update.block", "block present" if m else "no '## 08:35 ET 更新' block")
    if not m:
        return
    blk = text[m.start():]
    t = re.search(r"截至\s*(\d{1,2}:\d{2})\s*ET", blk)
    r.add(t is not None and hm("08:35") <= hm(t.group(1)) <= hm("09:10"), "update.window", t.group(1) if t else "no 截至 time")
    calls, probs = parse_calls(blk.replace("CALLS-UPDATE:", "CALLS:"))
    r.add(calls is not None and not probs, "update.CALLS_UPDATE_parse", "; ".join(probs) or "ok")
    r.add(any(x in blk for x in ("不变", "改为", "转")), "update.changed_or_unchanged_stated", "needs 不变 or new direction")
    r.add("http" in blk, "update.source_link", "needs the data source link")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--stage", choices=("notes", "update", "receipt"), default="notes")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--now", default=None, help='"YYYY-MM-DD HH:MM" in New York time (default: now)')
    ap.add_argument("--skip-market", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.strptime(a.now, "%Y-%m-%d %H:%M").replace(tzinfo=NY) if a.now else dt.datetime.now(NY)
    r = R()
    texts = check_files(r, a.root, a.date, a.stage, a.skip_market)
    mac, stk = texts["macro"], texts["stocks"]
    if a.stage == "update":
        check_update(r, mac)
    else:
        calls_all = {}
        if mac is not None:
            check_fresh(r, "macro", mac, "07:30", "08:20")
            c = check_calls(r, "macro", mac, CORE_MACRO)
            calls_all.update(c or {})
            check_levels(r, "macro", mac, CORE_MACRO)
            check_text_rules(r, "macro", mac)
        if stk is not None:
            check_fresh(r, "stocks", stk, "07:30", "08:20")
            c = check_calls(r, "stocks", stk, CORE_STOCKS)
            calls_all.update(c or {})
            check_levels(r, "stocks", stk, CORE_STOCKS)
            check_text_rules(r, "stocks", stk)
            check_actions(r, a.root, a.date, stk, calls_all, now)
        if a.stage == "receipt":
            check_receipt(r, a.root, a.date)
    npass = sum(1 for x in r.rows if x[0])
    if a.json:
        print(json.dumps([{"ok": o, "check": n, "detail": d} for o, n, d in r.rows], ensure_ascii=False))
    else:
        for ok, name, detail in r.rows:
            print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")
        print(f"RESULT: {'PASS' if not r.failed else 'FAIL'} ({npass} pass, {len(r.failed)} fail)")
    return 0 if not r.failed else 1


if __name__ == "__main__":
    sys.exit(main())
