#!/usr/bin/env python3
"""Weekly scorecard .

Inputs: one JSON per US session at <dir>/<YYYY-MM-DD>-actions.json, written by the brief
compile step (schema: date, qty{ticker: shares}, directions{party:{key:偏多|偏空|中性}},
actions{party:{ticker:{kind: open|limit|stop|hold, frac, level}}}, optional premarket{key: pct}).
Parties: desk (the merged research bot; "team" in old files), gemini, baseline (derived from premarket if present).
actions kinds: open | limit | stop | twoleg(up, down) | hold. twoleg: fills at up if high>=up, else at down if low<=down; if both are touched the worse (lower) exit is used.
Prices: Yahoo chart daily bars, cached in <dir>/prices-cache.json. Nothing is sent anywhere except public Yahoo chart requests for tickers.

Rule v1: 偏多 = close up; 偏空 = close down; 中性 = |chg| <= 1.5%. MKT scored on ^GSPC.
1-day sim vs all-hold: open = sell frac at open; limit fills if high >= level at max(level, open);
stop fills if low <= level at min(level, open); close-based triggers have no same-day effect.
Output: markdown to stdout. Exit 0 always; prints `no_change: no action files` if none.
Daily mode `--day YYYY-MM-DD`: the 「上一交易日复盘」 block for the brief (per party: hits, 1-day sim vs all-hold in
US$ and RM at the stated USD/MYR, biggest miss). Script only, no model. Baseline does not trade, so its P/L equals all-hold.
"""
from __future__ import annotations
import argparse, json, os, sys, urllib.request, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SYM = {"MKT": "^GSPC"}
GAP = {"default": 0.010, "MKT": 0.005}   # baseline: |premarket| >= gap -> same direction, else 中性
TOL = 0.0005
TARGETS = {  # 2-4 week pass/fail 
    "hit_rate": 0.65, "neutral_share_max": 0.25, "neutral_hit_min": 0.60,
}


def fetch(sym: str, start: date, end: date) -> dict:
    p1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    p2 = int(datetime(end.year, end.month, end.day, tzinfo=timezone.utc).timestamp()) + 86400 * 2
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?period1={p1}&period2={p2}&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    r = json.load(urllib.request.urlopen(req, timeout=20))["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(r["timestamp"]):
        d = datetime.fromtimestamp(ts + r["meta"].get("gmtoffset", -18000), tz=timezone.utc).date().isoformat()
        if q["close"][i] is not None:
            out[d] = {"o": q["open"][i], "h": q["high"][i], "l": q["low"][i], "c": q["close"][i]}
    return out


def prices_for(syms: set[str], days: list[str], cache_path: Path) -> dict:
    cache = json.loads(cache_path.read_text()) if cache_path.is_file() else {}
    start = date.fromisoformat(days[0]) - timedelta(days=7)
    end = date.fromisoformat(days[-1])
    for s in sorted(syms):
        have = cache.get(s, {})
        if all(d in have for d in days):
            continue
        try:
            cache[s] = {**have, **fetch(s, start, end)}
            time.sleep(0.3)
        except Exception as e:  # keep going; the ticker is reported as unscored
            print(f"warn: fetch {s} failed: {e}", file=sys.stderr)
    cache_path.write_text(json.dumps(cache))
    return cache


def prev_session(bars: dict, day: str) -> str | None:
    earlier = [d for d in bars if d < day]
    return max(earlier) if earlier else None


def v1(direction: str, chg: float) -> bool:
    if direction == "偏多":
        return chg > 0
    if direction == "偏空":
        return chg < 0
    return abs(chg) <= 0.015


def baseline_dirs(pre: dict) -> dict:
    out = {}
    for k, pct in pre.items():
        g = GAP.get(k, GAP["default"])
        out[k] = "偏多" if pct / 100 >= g else "偏空" if pct / 100 <= -g else "中性"
    return out


def sim(q, bar, pc, a):
    hold = q * (bar["c"] - pc)
    if not a or a.get("kind") in (None, "hold"):
        return hold, False
    f, lv, k = a.get("frac", 1.0), a.get("level"), a["kind"]
    if k == "auto":  # Gemini 减仓 at trigger_usd: limit above prior close, stop below, open if within 0.1%
        k = "open" if lv is None or abs(lv / pc - 1) <= 0.001 else ("limit" if lv > pc else "stop")
    ex = None
    if k == "open":
        ex = bar["o"]
    elif k == "limit" and bar["h"] >= lv - TOL:
        ex = max(lv, bar["o"])
    elif k == "stop" and bar["l"] <= lv + TOL:
        ex = min(lv, bar["o"])
    elif k == "twoleg":
        up, dn = a.get("up"), a.get("down")
        c = []
        if up is not None and bar["h"] >= up - TOL:
            c.append(max(up, bar["o"]))
        if dn is not None and bar["l"] <= dn + TOL:
            c.append(min(dn, bar["o"]))
        ex = min(c) if c else None
    if ex is None:
        return hold, False
    return q * f * (ex - pc) + q * (1 - f) * (bar["c"] - pc), True


LABEL = {"desk": "Desk", "team": "团队（旧）", "gemini": "Gemini", "baseline": "基线（跳空规则）"}


def day_block(d: dict, P: dict, fx: float) -> str:
    day = d["date"]
    dirs = dict(d["directions"])
    if d.get("premarket"):
        dirs["baseline"] = baseline_dirs(d["premarket"])
    order = [p for p in ("desk", "team", "gemini", "baseline") if p in dirs or p in d["actions"]]
    hold_pl, unscored = 0.0, []
    res = {p: {"n": 0, "hit": 0, "miss": [], "pl": 0.0, "worst": None} for p in order}
    for p in order:
        for k, direction in dirs.get(p, {}).items():
            bars = P.get(SYM.get(k, k), {})
            pd = prev_session(bars, day)
            if day not in bars or not pd:
                unscored.append(f"{p} {k}")
                continue
            chg = bars[day]["c"] / bars[pd]["c"] - 1
            ok = v1(direction, chg)
            res[p]["n"] += 1; res[p]["hit"] += ok
            if not ok:
                res[p]["miss"].append((abs(chg), f"{'大盘' if k == 'MKT' else k} {direction}，实际 {chg:+.2%}"))
    for t, q in d["qty"].items():
        bars = P.get(t, {})
        pd = prev_session(bars, day)
        if day not in bars or not pd:
            unscored.append(f"P/L {t}")
            continue
        bar, pc = bars[day], bars[pd]["c"]
        h = q * (bar["c"] - pc)
        hold_pl += h
        for p in order:
            act = d["actions"].get(p, {}).get(t) if p != "baseline" else None
            pl, _ = sim(q, bar, pc, act)
            res[p]["pl"] += pl
            rel = pl - h
            if act and (res[p]["worst"] is None or rel < res[p]["worst"][0]):
                res[p]["worst"] = (rel, f"{t} 动作少赚 US${-rel:.2f}（RM {-rel * fx:.2f}）")
    L = [f"## 上一交易日复盘（{day}，USD/MYR {fx:.4f}）", "",
         f"全持有当日：US${hold_pl:+.2f}（RM {hold_pl * fx:+.2f}）。规则 v1：偏多=收涨，偏空=收跌，中性=|涨跌|<=1.5%。", "",
         "| 方 | 方向命中 | 1 日模拟对全持有 US$ | 对全持有 RM | 最大失误 |", "|---|---|---:|---:|---|"]
    for p in order:
        r = res[p]
        rel = 0.0 if p == "baseline" else r["pl"] - hold_pl
        if r["miss"]:
            worst = max(r["miss"])[1]
        elif r["worst"] and r["worst"][0] < -0.005:
            worst = r["worst"][1]
        else:
            worst = "无"
        note = "（不动持仓，等于全持有）" if p == "baseline" else ""
        L.append(f"| {LABEL.get(p, p)} | {r['hit']}/{r['n']} | {rel:+.2f}{note} | {rel * fx:+.2f} | {worst} |")
    if p_unknown := [p for p in ("gemini",) if p in order and not d["actions"].get(p)]:
        L.append("\nGemini 当日无可换算的持仓动作，模拟盈亏按全持有计。")
    if d.get("in_sample"):
        L.append("\n样本内参照（2026-12-01 至 12-04 回填），不计入复核判定。")
    if unscored:
        L.append("\n未评分：" + "；".join(unscored[:10]))
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, default=Path(os.environ.get("TEAM_ROOT") or Path(__file__).resolve().parent.parent) / "daily" / "actions")
    ap.add_argument("--from", dest="d0", default=None)
    ap.add_argument("--to", dest="d1", default=None)
    ap.add_argument("--fx", type=float, default=None, help="USD/MYR; default Yahoo MYR=X close of last day")
    ap.add_argument("--day", default=None, help="daily mode: 上一交易日复盘 block for one session")
    a = ap.parse_args(argv)
    if a.day:
        f = a.dir / f"{a.day}-actions.json"
        if not f.is_file():
            print(f"## 上一交易日复盘（{a.day}）\n\n未获取：没有 {f.name}（当天未入库）。")
            return 0
        d = json.loads(f.read_text())
        syms = {"MYR=X"} | set(d["qty"]) | {SYM.get(k, k) for p in d["directions"].values() for k in p}
        syms |= {SYM.get(k, k) for k in (d.get("premarket") or {})}
        P = prices_for(syms, [a.day], a.dir / "prices-cache.json")
        myr = P.get("MYR=X", {})
        fx = a.fx or (myr[max(x for x in myr if x <= a.day)]["c"] if myr else None)
        if fx is None:
            print(f"## 上一交易日复盘（{a.day}）\n\n未获取：USD/MYR 报价缺失，请用 --fx 指定。")
            return 0
        print(day_block(d, P, fx))
        return 0
    files = sorted(a.dir.glob("*-actions.json"))
    days_data = [json.loads(f.read_text()) for f in files]
    days_data = [d for d in days_data if (not a.d0 or d["date"] >= a.d0) and (not a.d1 or d["date"] <= a.d1)]
    if not days_data:
        print("no_change: no action files")
        return 0
    days = [d["date"] for d in days_data]
    syms = {"MYR=X"}
    for d in days_data:
        syms |= set(d["qty"])
        for p in d["directions"].values():
            syms |= {SYM.get(k, k) for k in p}
    P = prices_for(syms, days, a.dir / "prices-cache.json")
    fx = a.fx or P["MYR=X"][max(x for x in P["MYR=X"] if x <= days[-1])]["c"]
    parties = sorted({p for d in days_data for p in d["directions"]} | {p for d in days_data for p in d["actions"]})
    if any(d.get("premarket") for d in days_data):
        parties.append("baseline")
    st = {p: {"n": 0, "hit": 0, "neu": 0, "neu_hit": 0, "pl": 0.0, "trig": 0, "fill": 0} for p in parties}
    hold_pl = 0.0
    unscored = []
    for d in days_data:
        day = d["date"]
        dirs = dict(d["directions"])
        if d.get("premarket"):
            dirs["baseline"] = baseline_dirs(d["premarket"])
        for p, calls in dirs.items():
            for k, direction in calls.items():
                bars = P.get(SYM.get(k, k), {})
                pd = prev_session(bars, day)
                if day not in bars or not pd:
                    unscored.append(f"{day} {p} {k}")
                    continue
                chg = bars[day]["c"] / bars[pd]["c"] - 1
                ok = v1(direction, chg)
                s = st[p]; s["n"] += 1; s["hit"] += ok
                if direction == "中性":
                    s["neu"] += 1; s["neu_hit"] += ok
        for t, q in d["qty"].items():
            bars = P.get(t, {})
            pd = prev_session(bars, day)
            if day not in bars or not pd:
                unscored.append(f"{day} P/L {t}")
                continue
            bar, pc = bars[day], bars[pd]["c"]
            hold_pl += q * (bar["c"] - pc)
            for p in parties:
                act = d["actions"].get(p, {}).get(t) if p != "baseline" else None
                pl, filled = sim(q, bar, pc, act)
                st[p]["pl"] += pl
                if act and act.get("kind") in ("limit", "stop", "twoleg"):
                    st[p]["trig"] += 1; st[p]["fill"] += filled
    print(f"# 周度记分卡 {days[0]} 至 {days[-1]}（{len(days)} 个交易日，USD/MYR {fx:.4f}）\n")
    print("| 方 | 命中 | 命中率 | 中性占比 | 中性命中 | 1 日模拟 US$ | RM | 对全持有 US$ | RM | 价位触发成交 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    print(f"| 全持有 | — | — | — | — | {hold_pl:+.2f} | {hold_pl*fx:+.2f} | — | — | — |")
    for p in parties:
        s = st[p]
        n = s["n"] or 1
        pl = s["pl"] if p != "baseline" else float("nan")
        rel = pl - hold_pl
        pls = "—" if p == "baseline" else f"{pl:+.2f} | {pl*fx:+.2f} | {rel:+.2f} | {rel*fx:+.2f}"
        if p == "baseline":
            pls = "— | — | — | —"
        print(f"| {p} | {s['hit']}/{s['n']} | {s['hit']/n:.0%} | {s['neu']/n:.0%} | "
              f"{s['neu_hit']}/{s['neu']} | {pls} | {s['fill']}/{s['trig']} |")
    t = st.get("desk") or st.get("team")
    if t and t["n"]:
        print("\n## 团队目标核对")
        checks = [
            ("命中率 >= 65%", t["hit"] / t["n"] >= TARGETS["hit_rate"]),
            ("命中率 >= 基线（无盘前数据则记未过）", "baseline" in st and st["baseline"]["n"] > 0 and t["hit"] / t["n"] >= st["baseline"]["hit"] / st["baseline"]["n"]),
            ("中性占比 <= 25%", t["neu"] / t["n"] <= TARGETS["neutral_share_max"]),
            ("中性命中 >= 60%", t["neu"] == 0 or t["neu_hit"] / t["neu"] >= TARGETS["neutral_hit_min"]),
            ("1 日模拟 >= 全持有", t["pl"] >= hold_pl - 1e-9),
            ("不落后 Gemini 超过 US$5/周", "gemini" not in st or t["pl"] >= st["gemini"]["pl"] - 5 * max(1, len(days) / 5)),
            ("价位触发成交 >= 30%", t["trig"] == 0 or t["fill"] / t["trig"] >= 0.30),
        ]
        for name, ok in checks:
            print(f"- {'通过' if ok else '未过'}：{name}")
        print(f"\n样本：团队 {t['n']} 条判断。至少约 67 条才能区分 65% 与 50%（单边 5%，功效 80%）；少于此数只算参考。")
    if unscored:
        print(f"\n未评分 {len(unscored)} 项：" + "；".join(unscored[:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
