#!/usr/bin/env python3
"""Build daily/actions/<date>-actions.json from Desk's notes .

Reads: daily/<date>-desk-macro.md and -desk-stocks.md (last `CALLS:` / `ACTIONS:` lines),
daily/<date>-gemini-macro.json (directions), positions.md (share counts; user-supplied, never committed).
Writes: daily/actions/<date>-actions.json for scorecard.py (parties desk, gemini; baseline from premarket).
Gemini holding actions from leveraged-gemini.json: 清仓 = sell all at open; 减仓 = sell 50% at trigger_usd
(kind auto: scorecard.py makes it a limit above prior close, a stop below it, the open if within 0.1%).
Idempotent: rewrites the same file. Prints `no_change: no desk notes` if nothing to read.

ACTIONS grammar (one line, ';' separated):
  SOXL=清仓@开盘 | TQQQ=减仓50%@开盘 | NVDA=减仓50%@上US$152.3|下US$140.1 | MSFT=持有 | SQQQ=沿用2
  减仓 without a percent = 50%. 沿用N / 持有 = hold. 上=limit up leg, 下=stop-down leg.
"""
from __future__ import annotations
import argparse, json, os, re, sys
from pathlib import Path

ROOT = Path(os.environ.get("TEAM_ROOT") or Path(__file__).resolve().parent.parent)
KEY = {"MACRO": "MKT"}
CALLS_RE = re.compile(r"^CALLS:\s*(.+)$", re.M)
ACT_RE = re.compile(r"^ACTIONS:\s*(.+)$", re.M)


def last(rx, text):
    m = None
    for m in rx.finditer(text):
        pass
    return m.group(1) if m else ""


def parse_calls(text):
    dirs, pre = {}, {}
    for part in last(CALLS_RE, text).split(";"):
        if "=" not in part:
            continue
        t, rest = part.split("=", 1)
        f = [x.strip() for x in rest.split("/")]
        t = t.strip().upper().replace("US.", "")
        if f and f[0] in ("偏多", "偏空", "中性"):
            k = KEY.get(t, t)
            dirs[k] = f[0]
            if len(f) >= 4:
                try:
                    pre[k] = (float(f[2].replace(",", "")) / float(f[3].replace(",", "")) - 1) * 100
                except (ValueError, ZeroDivisionError):
                    pass
    return dirs, pre


def parse_actions(text):
    out = {}
    for part in last(ACT_RE, text).split(";"):
        if "=" not in part:
            continue
        t, body = part.split("=", 1)
        t, body = t.strip().upper().replace("US.", ""), body.strip()
        if body.startswith(("持有", "沿用")) or not body:
            continue
        pct = re.search(r"(\d+(?:\.\d+)?)%", body)
        frac = 1.0 if body.startswith("清仓") else (float(pct.group(1)) / 100 if pct else 0.5)
        up = re.search(r"上US\$\s*([\d,.]+)", body)
        dn = re.search(r"下US\$\s*([\d,.]+)", body)
        if "@开盘" in body:
            out[t] = {"kind": "open", "frac": frac}
        elif up or dn:
            a = {"kind": "twoleg", "frac": frac}
            if up:
                a["up"] = float(up.group(1).replace(",", ""))
            if dn:
                a["down"] = float(dn.group(1).replace(",", ""))
            out[t] = a
    return out


def parse_positions(path: Path):
    qty = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\|\s*US\.([A-Z.]+)\b[^|]*\|\s*([\d.]+)\s*\|", line)
        if m:
            qty[m.group(1)] = float(m.group(2))
    return qty


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--root", type=Path, default=ROOT)
    a = ap.parse_args(argv)
    daily = a.root / "daily"
    texts = [(daily / f"{a.date}-desk-{n}.md") for n in ("macro", "stocks")]
    texts = [p.read_text(encoding="utf-8") for p in texts if p.is_file()]
    if not texts:
        print("no_change: no desk notes")
        return 0
    dirs, pre, acts = {}, {}, {}
    for t in texts:
        d, p = parse_calls(t)
        dirs.update(d); pre.update(p); acts.update(parse_actions(t))
    gem = {}
    gp = daily / f"{a.date}-gemini-macro.json"
    if gp.is_file():
        g = json.loads(gp.read_text(encoding="utf-8"))
        if g.get("status") == "complete":
            r = g.get("result") or {}
            if (r.get("market") or {}).get("direction") in ("偏多", "偏空", "中性"):
                gem["MKT"] = r["market"]["direction"]
            for t in r.get("tickers") or []:
                if t.get("direction") in ("偏多", "偏空", "中性"):
                    gem[t["ticker"].upper()] = t["direction"]
    gact = {}
    gl = daily / f"{a.date}-leveraged-gemini.json"
    if gl.is_file():
        g = json.loads(gl.read_text(encoding="utf-8"))
        if g.get("status") == "complete":
            for h in (g.get("result") or {}).get("holdings") or []:
                t, act, lv = str(h.get("ticker", "")).upper(), h.get("action"), h.get("trigger_usd")
                if act == "清仓":
                    gact[t] = {"kind": "open", "frac": 1.0}
                elif act == "减仓":
                    # trigger vs prior close is resolved in scorecard.py: above = limit, below = stop, about equal = open
                    gact[t] = {"kind": "auto", "frac": 0.5, "level": lv} if lv else {"kind": "open", "frac": 0.5}
    qty = parse_positions(a.root / "positions.md") if (a.root / "positions.md").is_file() else {}
    out = {"date": a.date, "qty": qty, "directions": {"desk": dirs, **({"gemini": gem} if gem else {})},
           "actions": {"desk": acts, **({"gemini": gact} if gact else {})}, "premarket": pre}
    (daily / "actions").mkdir(exist_ok=True)
    (daily / "actions" / f"{a.date}-actions.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"ok: {len(dirs)} desk calls, {len(acts)} actions, {len(gem)} gemini calls, {len(qty)} holdings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
