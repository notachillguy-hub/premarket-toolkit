#!/usr/bin/env python3
"""fallback_brief.py: script-only mini brief when Desk's receipt is missing at 08:25 ET .

Baseline directions from the gap rule only (|gap| >= 1.0% -> that direction; ES/NQ >= 0.5%; else 中性);
every holding is 持有 labelled 「脚本基线，非 Desk 判断」; any quote it cannot get is 无法判断.
No Gemini, no model, no orders, no secrets. Stdlib only. Writes daily/<date>-fallback-brief.md (+ prints the path).

Usage: fallback_brief.py --date YYYY-MM-DD [--root DIR] [--quotes-json FILE] [--out FILE] [--stdout]
  --quotes-json: {"QQQ": {"pre": 661.67, "prior": 672.16, "time": "07:33"}, ...}  (fixture mode, no network)
"""
from __future__ import annotations
import argparse, datetime as dt, json, os, re, sys, urllib.parse, urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ROOT = Path(os.environ.get("TEAM_ROOT") or Path(__file__).resolve().parent.parent)
SYMS = {"MACRO": "ES=F", "NQ": "NQ=F", "QQQ": "QQQ", "SMH": "SMH", "NVDA": "NVDA", "AMD": "AMD", "TSLA": "TSLA", "MSFT": "MSFT"}
UA = "Mozilla/5.0 (premarket-toolkit fallback_brief)"


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["chart"]["result"][0]


def live_quote(sym: str, date: str) -> dict:
    q = urllib.parse.quote(sym)
    try:
        daily = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?interval=1d&range=2mo")
        prior, pdate = None, None
        for ts, c in zip(daily.get("timestamp", []), daily["indicators"]["quote"][0]["close"]):
            d = dt.datetime.fromtimestamp(ts, NY).date().isoformat()
            if c is not None and d < date:
                prior, pdate = c, d
        intr = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?interval=5m&range=1d&includePrePost=true")
        pre, ptime = None, None
        for ts, c in zip(intr.get("timestamp", []), intr["indicators"]["quote"][0]["close"]):
            t = dt.datetime.fromtimestamp(ts, NY)
            if c is not None and t.date().isoformat() == date and (t.hour, t.minute) < (9, 30):
                pre, ptime = c, t.strftime("%H:%M")
        return {"pre": pre, "prior": prior, "time": ptime, "prior_date": pdate}
    except Exception as e:  # unavailable -> 无法判断, never guess
        return {"pre": None, "prior": None, "time": None, "error": type(e).__name__}


def baseline(label: str, pre, prior) -> tuple[str, str]:
    if pre is None or not prior:
        return "无法判断", "报价未获取"
    gap = pre / prior - 1
    th = 0.005 if label in ("MACRO", "NQ") else 0.010
    d = "偏多" if gap >= th else "偏空" if gap <= -th else "中性"
    return d, f"{gap:+.2%}"


def us_holdings(pos_text: str) -> list[str]:
    return [m.group(1) for l in pos_text.splitlines()
            if (m := re.match(r"\|\s*US\.([A-Z.]+)\b[^|]*\|\s*[\d.]+\s*\|", l))]


def build(date: str, quotes: dict, holdings: list[str]) -> str:
    now = dt.datetime.now(NY)
    L = [f"# 回退迷你简报 · {date} — 生成 {now:%H:%M} ET（{now.astimezone(ZoneInfo('Asia/Kuala_Lumpur')):%H:%M} MYT）",
         "**Desk 今日未交回执：以下为脚本基线（跳空规则），不是 Desk 判断，不含宏观解读和持仓触发价。** 非交易指令。", "",
         "| 标的 | 脚本基线方向 | 盘前 | 前收 | 跳空 | 报价时点 |", "|---|---|---:|---:|---:|---|"]
    for lab in SYMS:
        q = quotes.get(SYMS[lab]) or quotes.get(lab) or {}
        d, g = baseline(lab, q.get("pre"), q.get("prior"))
        unit = "" if lab in ("MACRO", "NQ") else "US$"
        pre = f"{unit}{q['pre']:,.2f}" if q.get("pre") is not None else "未获取"
        pr = f"{unit}{q['prior']:,.2f}" if q.get("prior") else "未获取"
        tm = f"{q['time']} ET" if q.get("time") else "未获取"
        L.append(f"| {'MACRO（ES）' if lab == 'MACRO' else lab} | {d} | {pre} | {pr} | {g if d != '无法判断' else '—'} | {tm} |")
    L += ["", "## 持仓（全部美股）", "全部 持有：脚本基线，非 Desk 判断；无新触发价。上一份 Desk 动作（若有）见前一日 desk-stocks.md，仍以「沿用」处理。", "",
          "持有: " + ", ".join(holdings) if holdings else "持仓清单未读取：无法判断", "",
          "跳空规则：|跳空|≥1.0%（ES/NQ ≥0.5%）取该方向，否则 中性；未获取的报价记 无法判断。来源：Yahoo chart，脚本直接读取，不经模型。"]
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--quotes-json")
    ap.add_argument("--out")
    ap.add_argument("--stdout", action="store_true")
    a = ap.parse_args(argv)
    if a.quotes_json:
        quotes = json.loads(Path(a.quotes_json).read_text())
    else:
        quotes = {s: live_quote(s, a.date) for s in SYMS.values()}
    pos = (a.root / "positions.md")
    holdings = us_holdings(pos.read_text(encoding="utf-8")) if pos.exists() else []
    text = build(a.date, quotes, holdings)
    if a.stdout:
        print(text)
        return 0
    out = Path(a.out) if a.out else a.root / "daily" / f"{a.date}-fallback-brief.md"
    out.write_text(text, encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
