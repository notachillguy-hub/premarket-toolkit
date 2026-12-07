#!/usr/bin/env python3
"""Append-only pre-market direction log, scored the next session against official closes.

Predictions are appended once and never have their direction rewritten.
score adds close / close_chg_pct / result / rule / scored_at on the same
line, leaving already-scored rows untouched. Official closes come from
$PRICE_DATA_DIR/<TICKER>.csv (default scripts/data), or from --close TICKER=price when
that file is missing. A stale or gapped CSV is left unscored; nothing is
estimated. score on an empty or missing log is a no-op (exit 0).

Usage:
  pred_log.py append --date YYYY-MM-DD --ticker NVDA --direction 中性 \\
      --prior-close 165.05 --premarket 156.50 --asof-et 08:38 --source kai
  pred_log.py score --date YYYY-MM-DD [--close TICKER=price ...]
  pred_log.py card --date YYYY-MM-DD
  pred_log.py ingest --date YYYY-MM-DD --bot desk [--root DIR]
  pred_log.py week --date YYYY-MM-DD
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from market_open import status

ROOT = Path(os.environ.get("TEAM_ROOT") or Path(__file__).resolve().parent.parent)
DEFAULT_LOG = ROOT / "daily" / "pred-log.jsonl"
DEFAULT_DATA = Path(os.environ.get("PRICE_DATA_DIR") or Path(__file__).resolve().parent / "data")
RULE = "v1"
NEUTRAL_BAND = 0.015
DIRECTIONS = ("偏多", "中性", "偏空")
PRED_FIELDS = (
    "date",
    "ticker",
    "direction",
    "confidence",
    "prior_close",
    "premarket",
    "asof_et",
    "source",
)
OPTIONAL_PRED_FIELDS = ("bot", "kind", "invalidation", "in_sample")
BOTS = ("sage", "kai", "desk", "gemini", "baseline")
BOT_LABEL = {"sage": "Sage", "kai": "Kai", "desk": "Desk", "gemini": "Gemini", "baseline": "基线"}
BOT_ORDER = {"sage": 0, "kai": 1, "desk": 2, "gemini": 3, "baseline": 4}
MACRO_TICKER = "MACRO"
MACRO_CLOSE_ALIASES = ("MACRO", "ES", "ES=F")
# Comma-grouped first (must contain a comma), then a plain number of any length.
NUM = r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)"
DIR_ALIASES = {
    "偏多": "偏多",
    "看多": "偏多",
    "bullish": "偏多",
    "bull": "偏多",
    "偏空": "偏空",
    "看空": "偏空",
    "bearish": "偏空",
    "bear": "偏空",
    "中性": "中性",
    "neutral": "中性",
}
BELOW_VERBS = ("跌破", "下破", "失守", "跌回", "放量破")
ABOVE_VERBS = ("站稳", "站回", "站上", "升破", "涨破", "突破")


def parse_day(raw: str) -> date:
    return date.fromisoformat(raw)


def norm_ticker(raw: str) -> str:
    t = raw.strip().upper()
    if t.startswith("US."):
        t = t[3:]
    return t


def prev_trading_day(d: date) -> date:
    cur = d - timedelta(days=1)
    for _ in range(14):
        line, code = status(cur)
        if code == 0:
            return cur
        cur -= timedelta(days=1)
    raise SystemExit(f"error: could not find a US trading day before {d.isoformat()}")


def default_today() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def load_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows: list[dict] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def dump_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    tmp.replace(path)


def money(v: float) -> str:
    return f"US${v:.2f}"


def pct_points(chg: float) -> str:
    return f"{chg * 100:+.2f}%"


def result_zh(result: str) -> str:
    return {"hit": "命中", "miss": "未中", "unscored": "未计分"}.get(result, result)


def csv_close(data_dir: Path, ticker: str, d: date) -> tuple[float | None, str]:
    path = data_dir / f"{ticker}.csv"
    if not path.is_file():
        return None, "missing_file"
    found: float | None = None
    last: date | None = None
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "Date" not in reader.fieldnames or "Close" not in reader.fieldnames:
            return None, "missing_file"
        for row in reader:
            raw = (row.get("Date") or "").strip()
            if not raw:
                continue
            rd = date.fromisoformat(raw[:10])
            last = rd if last is None or rd > last else last
            if rd == d:
                found = float(row["Close"])
    if found is not None:
        return found, "ok"
    if last is None or last < d:
        return None, "stale"
    return None, "missing_date"


def resolve_close(
    ticker: str, d: date, data_dir: Path, overrides: dict[str, float]
) -> tuple[float | None, str]:
    if ticker == MACRO_TICKER:
        last_st = "missing_file"
        for name in MACRO_CLOSE_ALIASES:
            close, st = csv_close(data_dir, name, d)
            last_st = st
            if st == "ok" and close is not None:
                return close, "ok"
        for name in MACRO_CLOSE_ALIASES:
            if name in overrides:
                return overrides[name], "override"
        return None, last_st
    close, st = csv_close(data_dir, ticker, d)
    if st == "ok" and close is not None:
        return close, "ok"
    if ticker in overrides:
        return overrides[ticker], "override"
    return None, st


def v1_result(direction: str, close: float, prior: float) -> str:
    if prior == 0:
        return "unscored"
    if direction == "偏多":
        return "hit" if close > prior else "miss"
    if direction == "偏空":
        return "hit" if close < prior else "miss"
    if direction == "中性":
        return "hit" if abs(close / prior - 1) <= NEUTRAL_BAND else "miss"
    return "unscored"


def parse_close_flags(values: list[str] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in values or []:
        if "=" not in item:
            raise SystemExit(f"error: --close expects TICKER=price, got {item!r}")
        ticker, raw = item.split("=", 1)
        ticker = norm_ticker(ticker)
        try:
            out[ticker] = float(raw)
        except ValueError as exc:
            raise SystemExit(f"error: bad --close price for {ticker}: {raw!r}") from exc
    return out


def cmd_append(args: argparse.Namespace) -> int:
    ticker = norm_ticker(args.ticker)
    direction = args.direction
    if direction not in DIRECTIONS:
        raise SystemExit(f"error: --direction must be one of {', '.join(DIRECTIONS)}")
    path: Path = args.log
    rows = load_rows(path)
    day = args.date
    bot = norm_bot(getattr(args, "bot", None) or "")
    if already_recorded(rows, day, ticker, bot):
        print(f"no_change: already recorded {ticker} {day}", file=sys.stdout)
        return 0
    rec = {
        "date": day,
        "ticker": ticker,
        "direction": direction,
        "confidence": args.confidence,
        "prior_close": float(args.prior_close),
        "premarket": float(args.premarket),
        "asof_et": args.asof_et,
        "source": args.source,
    }
    kind = getattr(args, "kind", None)
    invalidation = getattr(args, "invalidation", None)
    if bot:
        rec["bot"] = bot
    if kind:
        rec["kind"] = kind
    if invalidation:
        rec["invalidation"] = invalidation
    if getattr(args, "in_sample", False):
        rec["in_sample"] = True  # backfilled reference rows; excluded from pass/fail reviews
    rows.append(rec)
    dump_rows(path, rows)
    print(f"appended {ticker} {day} {direction}")
    return 0


def pred_date_for_score(brief_date: date) -> date:
    return prev_trading_day(brief_date)


def cmd_score(args: argparse.Namespace) -> int:
    path: Path = args.log
    if not path.is_file():
        print("no_change: empty log")
        return 0
    rows = load_rows(path)
    if not rows:
        print("no_change: empty log")
        return 0
    brief = parse_day(args.date)
    target = pred_date_for_score(brief)
    target_s = target.isoformat()
    overrides = parse_close_flags(args.close)
    prior_overrides = parse_close_flags(getattr(args, "prior", []))
    pending = [r for r in rows if r.get("date") == target_s]
    if not pending:
        print(f"no_change: no predictions for {target_s}")
        return 0
    scored = 0
    skipped = 0
    unscored = 0
    for row in pending:
        if row.get("result") in ("hit", "miss"):
            skipped += 1
            continue
        ticker = norm_ticker(str(row.get("ticker", "")))
        close, st = resolve_close(ticker, target, args.data_dir, overrides)
        # Never rewrite prediction fields; only fill score fields.
        if close is None:
            row["result"] = "unscored"
            row["rule"] = RULE
            row["scored_at"] = brief.isoformat()
            row["unscored_reason"] = {
                "missing_file": "no csv and no --close",
                "stale": "csv stale (last date before session) and no --close",
                "missing_date": "csv missing that session and no --close",
            }.get(st, st)
            row.pop("close", None)
            row.pop("close_chg_pct", None)
            unscored += 1
            continue
        # 2026-12-05 proposal: rows ingested from notes may lack prior_close; never crash the whole run.
        raw_prior = row.get("prior_close")
        if raw_prior is None:
            raw_prior = prior_overrides.get(ticker)
            if raw_prior is not None:
                row["prior_close"] = raw_prior
        if raw_prior is None:
            row["result"] = "unscored"
            row["rule"] = RULE
            row["scored_at"] = brief.isoformat()
            row["unscored_reason"] = "missing prior_close (pass --prior TICKER=price)"
            unscored += 1
            continue
        prior = float(raw_prior)
        if prior == 0:
            row["result"] = "unscored"
            row["rule"] = RULE
            row["scored_at"] = brief.isoformat()
            row["unscored_reason"] = "prior_close is 0"
            unscored += 1
            continue
        chg = close / prior - 1
        row["close"] = round(close, 4)
        row["close_chg_pct"] = round(chg, 4)
        row["result"] = v1_result(str(row.get("direction", "")), close, prior)
        row["rule"] = RULE
        row["scored_at"] = brief.isoformat()
        row.pop("unscored_reason", None)
        scored += 1
    dump_rows(path, rows)
    print(
        f"scored {target_s} as of {brief.isoformat()}: "
        f"{scored} new, {skipped} already scored, {unscored} unscored"
    )
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    path: Path = args.log
    if not path.is_file() or not load_rows(path):
        print("no_change: empty log")
        return 0
    rows = load_rows(path)
    brief = parse_day(args.date)
    target = pred_date_for_score(brief)
    target_s = target.isoformat()
    chosen = [r for r in rows if r.get("date") == target_s]
    if not chosen:
        print(f"no_change: no predictions for {target_s}")
        return 0
    graded = [r for r in chosen if r.get("result") in ("hit", "miss")]
    if not graded:
        print(f"no_change: no scored predictions for {target_s}")
        return 0
    hits = sum(1 for r in graded if r["result"] == "hit")
    total = len(graded)
    print(f"昨日预测复盘（规则 v1）：{hits}/{total}")
    print("| 标的 | 判断 | 把握 | 前收 | 收盘 | 涨跌 | 结果 |")
    print("|---|---|---|---|---|---|---|")
    for row in chosen:
        result = str(row.get("result", "unscored"))
        close_s = money(float(row["close"])) if "close" in row else "—"
        chg_s = pct_points(float(row["close_chg_pct"])) if "close_chg_pct" in row else "—"
        print(
            "| "
            + " | ".join(
                [
                    str(row.get("ticker", "")),
                    str(row.get("direction", "")),
                    str(row.get("confidence", "未给")),
                    money(float(row["prior_close"])),
                    close_s,
                    chg_s,
                    result_zh(result),
                ]
            )
            + " |"
        )
    return 0



def already_recorded(rows: list[dict], day: str, ticker: str, bot: str) -> bool:
    # Identity is (date, ticker, bot). A legacy row with no bot only
    # blocks another no-bot append, so Desk can sit beside Kai.
    for row in rows:
        if row.get("date") != day:
            continue
        if norm_ticker(str(row.get("ticker", ""))) != ticker:
            continue
        existing = norm_bot(str(row.get("bot") or ""))
        if bot:
            if existing == bot:
                return True
        elif not existing:
            return True
    return False


def norm_bot(raw: str | None) -> str:
    return (raw or "").strip().lower()


def infer_bot(row: dict) -> str:
    explicit = norm_bot(str(row.get("bot") or ""))
    if explicit in BOT_LABEL:
        return explicit
    source = str(row.get("source") or "").lower()
    for bot in BOTS:
        if re.search(rf"\b{bot}\b", source):
            return bot
    return ""


def row_bot(row: dict) -> str:
    return infer_bot(row)


def bot_label(bot: str) -> str:
    return BOT_LABEL.get(bot, "未标明")


def parse_direction(raw: str) -> str | None:
    token = re.split(r"[（(]", raw.strip(), maxsplit=1)[0].strip()
    return DIR_ALIASES.get(token, DIR_ALIASES.get(token.lower()))


def parse_num(raw: str) -> float | None:
    s = raw.replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def first_num(raw: str) -> float | None:
    m = re.search(r"(" + NUM + r")", raw)
    return parse_num(m.group(1)) if m else None


def first_usd(raw: str) -> float | None:
    m = re.search(r"US\$\s*(" + NUM + r")", raw)
    return parse_num(m.group(1)) if m else None


def first_asof_et(raw: str) -> str:
    m = re.search(r"(\d{1,2}:\d{2})\s*ET", raw)
    return m.group(1) if m else ""


def section_after(text: str, heading: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    grabbing = False
    for line in lines:
        if line.startswith("## "):
            title = line[3:].strip()
            if grabbing:
                break
            if title == heading or title.startswith(heading + " ") or title.startswith(heading + "（"):
                grabbing = True
            continue
        if grabbing:
            out.append(line)
    return "\n".join(out)


def dated_theses_block(text: str, day: str) -> str:
    return section_after(text, day)


def strip_inv_prefix(raw: str) -> str:
    return re.sub(r"^失效(?:信号)?\s*[：:]\s*", "", raw.strip())


def parse_pipe_call(ticker_raw: str, body: str, day: str) -> dict | None:
    ticker = norm_ticker(ticker_raw)
    if not ticker:
        return None
    parts = [p.strip() for p in re.split(r"\s*｜\s*", body) if p.strip() or p == ""]
    if len(parts) < 2:
        return None
    direction = parse_direction(parts[0])
    if direction is None:
        return None
    invalidation = ""
    source = ""
    if len(parts) >= 5:
        invalidation = strip_inv_prefix(parts[3])
        source = parts[4]
    elif len(parts) == 4:
        invalidation = strip_inv_prefix(parts[2])
        source = parts[3]
    elif len(parts) == 3:
        if parts[2].startswith("失效"):
            invalidation = strip_inv_prefix(parts[2])
        else:
            source = parts[2]
    rec = {
        "date": day,
        "ticker": ticker,
        "direction": direction,
        "confidence": "未给",
        "asof_et": first_asof_et(body),
        "source": source or "desk theses-desk.md",
        "bot": "desk",
        "kind": "stock",
        "invalidation": invalidation,
    }
    # Only "前收 US$…" is a prior. Do not take the first US$ — that is often
    # the invalidation level (站稳 US$155).
    prior_m = re.search(
        r"前收[^｜;；\n]*?US\$\s*(" + NUM + r")",
        body,
    )
    if prior_m:
        rec["prior_close"] = parse_num(prior_m.group(1))
    return rec


def parse_theses_desk(text: str, day: str) -> list[dict]:
    block = dated_theses_block(text, day)
    rows: list[dict] = []
    for line in block.splitlines():
        m = re.match(r"^-\s+([A-Za-z][A-Za-z0-9.]*)\s*：\s*(.*)$", line.strip())
        if not m:
            continue
        rec = parse_pipe_call(m.group(1), m.group(2), day)
        if rec:
            rows.append(rec)
    return rows


def parse_desk_stocks(text: str, day: str) -> list[dict]:
    block = section_after(text, "核心标的判断")
    if not block:
        block = text
    rows: list[dict] = []
    for line in block.splitlines():
        m = re.match(
            r"^-\s+\*\*([A-Za-z][A-Za-z0-9.]*)\s+(.+?)\*\*：\s*(.*)$",
            line.strip(),
        )
        if not m:
            continue
        direction = parse_direction(m.group(2))
        if direction is None:
            continue
        rest = m.group(3)
        inv_m = re.search(r"失效[信号]*\s*[：:]\s*(.+?)(?:\s*\[[^\]]+\]\(|$)", rest)
        invalidation = inv_m.group(1).strip().rstrip("。；;") if inv_m else ""
        prior = None
        prior_m = re.search(
            r"前收[^；;\n]*?US\$\s*(" + NUM + r")",
            rest,
        )
        if prior_m:
            prior = parse_num(prior_m.group(1))
        prem = None
        prem_m = re.search(
            r"盘前[^；;\n]*?US\$\s*(" + NUM + r")",
            rest,
        )
        if prem_m:
            prem = parse_num(prem_m.group(1))
        rec = {
            "date": day,
            "ticker": norm_ticker(m.group(1)),
            "direction": direction,
            "confidence": "未给",
            "asof_et": first_asof_et(rest),
            "source": "desk desk-stocks.md",
            "bot": "desk",
            "kind": "stock",
            "invalidation": invalidation,
        }
        if prior is not None:
            rec["prior_close"] = prior
        if prem is not None:
            rec["premarket"] = prem
        rows.append(rec)
    return rows


def parse_es_row(text: str) -> tuple[float | None, float | None, str]:
    prior = prem = None
    asof = ""
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        if not re.search(r"\bES\b|ES\s*期货", cells[0]):
            continue
        if "项目" in cells[0]:
            continue
        prior = first_num(re.sub(r"结算", "", cells[1]))
        prem = first_num(cells[2])
        asof = first_asof_et(line) or (first_asof_et(cells[3]) if len(cells) > 3 else "")
        break
    return prior, prem, asof


def parse_overall_judgment(text: str) -> tuple[str | None, str, str]:
    direction = None
    for line in text.splitlines():
        m = re.search(r"整体判断\s*[：:]\s*([^\s，,。]+)", line)
        if m:
            direction = parse_direction(m.group(1))
            break
    reverse = ""
    invalidation = ""
    for line in text.splitlines():
        if re.match(r"^反向情景\s*[：:]", line.strip()):
            reverse = re.sub(r"^反向情景\s*[：:]\s*", "", line.strip())
        if re.match(r"^失效信号\s*[：:]", line.strip()):
            invalidation = re.sub(r"^失效信号\s*[：:]\s*", "", line.strip())
    return direction, reverse, invalidation


def parse_desk_macro(text: str, day: str, source_name: str) -> dict | None:
    direction, _reverse, invalidation = parse_overall_judgment(text)
    if direction is None:
        return None
    prior, prem, asof = parse_es_row(text)
    rec: dict = {
        "date": day,
        "ticker": MACRO_TICKER,
        "direction": direction,
        "confidence": "未给",
        "asof_et": asof or first_asof_et(text),
        "source": source_name,
        "bot": "desk",
        "kind": "macro",
        "invalidation": invalidation,
    }
    if prior is not None:
        rec["prior_close"] = prior
    if prem is not None:
        rec["premarket"] = prem
    return rec


def merge_stock(primary: dict, filler: dict) -> dict:
    out = dict(filler)
    out.update({k: v for k, v in primary.items() if v not in (None, "")})
    for key in ("direction", "invalidation", "bot", "kind", "ticker", "date"):
        if primary.get(key):
            out[key] = primary[key]
    return out


def collect_desk_calls(root: Path, day: date) -> list[dict]:
    date_s = day.isoformat()
    daily = root / "daily"
    by_ticker: dict[str, dict] = {}
    stocks_path = daily / f"{date_s}-desk-stocks.md"
    if stocks_path.is_file():
        for rec in parse_desk_stocks(stocks_path.read_text(encoding="utf-8"), date_s):
            by_ticker[rec["ticker"]] = rec
    theses_path = root / "theses-desk.md"
    if theses_path.is_file():
        for rec in parse_theses_desk(theses_path.read_text(encoding="utf-8"), date_s):
            if rec["ticker"] in by_ticker:
                by_ticker[rec["ticker"]] = merge_stock(rec, by_ticker[rec["ticker"]])
            else:
                by_ticker[rec["ticker"]] = rec
    out = list(by_ticker.values())
    macro_path = daily / f"{date_s}-desk-macro.md"
    brief_path = daily / f"{date_s}-desk-brief.md"
    macro = None
    if macro_path.is_file():
        macro = parse_desk_macro(
            macro_path.read_text(encoding="utf-8"), date_s, "desk desk-macro.md"
        )
    if macro is None and brief_path.is_file():
        macro = parse_desk_macro(
            brief_path.read_text(encoding="utf-8"), date_s, "desk desk-brief.md"
        )
    if macro is not None:
        out.append(macro)
    out.sort(key=lambda r: (0 if r["ticker"] == MACRO_TICKER else 1, r["ticker"]))
    return out


CALLS_RE = re.compile(r"^CALLS:\s*(.+)$", re.M)
GAP_RULE = {"MACRO": 0.005, "default": 0.010}


def parse_calls_text(text: str, date_s: str, bot: str, source: str) -> list[dict]:
    """Parse the LAST `CALLS:` line of a note.

    Format: CALLS: NVDA=偏空/高/144.08/150.57; AMD=偏多/低; MACRO=偏空/中
    fields after the ticker: direction/confidence[/premarket price/prior close]
    (2026-12-05 merge-into-desk proposal). Premarket and prior close are optional.
    """
    m = None
    for m in CALLS_RE.finditer(text):
        pass
    if m is None:
        return []
    out = []
    for part in m.group(1).split(";"):
        if "=" not in part:
            continue
        ticker, rest = part.split("=", 1)
        fields = [x.strip() for x in rest.strip().split("/")]
        if not fields or fields[0] not in DIRECTIONS:
            continue
        t = norm_ticker(ticker.strip())
        rec = {"date": date_s, "ticker": t, "direction": fields[0],
               "confidence": (fields[1] if len(fields) > 1 and fields[1] else "未给"),
               "bot": bot, "kind": "macro" if t in (MACRO_TICKER, "QQQ", "SMH") else "stock",
               "source": source}
        if len(fields) >= 4:
            try:
                rec["premarket"] = float(fields[2].replace(",", ""))
                rec["prior_close"] = float(fields[3].replace(",", ""))
            except ValueError:
                pass
        out.append(rec)
    return out


def collect_calls_line(root: Path, day: date, bot: str) -> list[dict]:
    """Desk machine line (rollback also reads sage/kai). Desk: desk-macro.md then desk-stocks.md."""
    date_s = day.isoformat()
    names = {"desk": ["desk-macro", "desk-stocks"], "sage": ["macro"], "kai": ["analyst"]}[bot]
    by_ticker: dict[str, dict] = {}
    for name in names:
        path = root / "daily" / f"{date_s}-{name}.md"
        if path.is_file():
            for rec in parse_calls_text(path.read_text(encoding="utf-8"), date_s, bot, f"{path.name} CALLS"):
                by_ticker[rec["ticker"]] = rec
    return list(by_ticker.values())


def collect_baseline_calls(root: Path, day: date) -> list[dict]:
    """Gap rule on Desk's own premarket/prior-close numbers: |gap| >= threshold -> same side, else 中性."""
    out = []
    for rec in collect_calls_line(root, day, "desk"):
        if "premarket" not in rec or not rec.get("prior_close"):
            continue
        gap = rec["premarket"] / rec["prior_close"] - 1
        th = GAP_RULE["MACRO"] if rec["ticker"] == MACRO_TICKER else GAP_RULE["default"]
        d = "偏多" if gap >= th else "偏空" if gap <= -th else "中性"
        out.append({**rec, "direction": d, "bot": "baseline", "confidence": "未给",
                    "source": f"gap rule {gap * 100:+.2f}%"})
    return out


def collect_gemini_calls(root: Path, day: date) -> list[dict]:
    date_s = day.isoformat()
    path = root / "daily" / f"{date_s}-gemini-macro.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("status") != "complete":
        return []
    res = data.get("result") or {}
    out = []
    mk = (res.get("market") or {}).get("direction")
    if mk in DIRECTIONS:
        out.append({"date": date_s, "ticker": MACRO_TICKER, "direction": mk, "confidence": "未给",
                    "bot": "gemini", "kind": "macro", "source": path.name})
    for t in res.get("tickers") or []:
        if t.get("direction") in DIRECTIONS:
            out.append({"date": date_s, "ticker": norm_ticker(t["ticker"]), "direction": t["direction"],
                        "confidence": "未给", "bot": "gemini", "kind": "stock", "source": path.name,
                        "invalidation": t.get("invalidation", "")})
    return out


def append_new_rows(path: Path, records: list[dict]) -> tuple[int, int]:
    rows = load_rows(path)
    added = 0
    skipped = 0
    for rec in records:
        day = str(rec["date"])
        ticker = norm_ticker(str(rec["ticker"]))
        bot = norm_bot(str(rec.get("bot") or ""))
        if already_recorded(rows, day, ticker, bot):
            skipped += 1
            continue
        rows.append(rec)
        added += 1
    if added:
        dump_rows(path, rows)
    return added, skipped


def cmd_ingest(args: argparse.Namespace) -> int:
    bot = norm_bot(args.bot)
    day = parse_day(args.date)
    root: Path = args.root
    if bot == "desk":
        records = collect_calls_line(root, day, "desk") or collect_desk_calls(root, day)  # legacy notes: old parser
    elif bot in ("sage", "kai"):
        records = collect_calls_line(root, day, bot)
    elif bot == "gemini":
        records = collect_gemini_calls(root, day)
    else:
        records = collect_baseline_calls(root, day)
    if not records:
        print(f"no_change: no {bot} calls for {day.isoformat()}")
        return 0
    added, skipped = append_new_rows(args.log, records)
    if added == 0:
        print(f"no_change: already recorded desk calls for {day.isoformat()}")
        return 0
    print(f"ingested {added} {bot} rows for {day.isoformat()} ({skipped} already present)")
    return 0


def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_days(d: date) -> list[date]:
    start = week_monday(d)
    end = start + timedelta(days=4)
    days: list[date] = []
    cur = start
    while cur <= end:
        if status(cur)[1] == 0:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def parse_invalidation_levels(text: str) -> list[tuple[str, float]]:
    if not text:
        return []
    levels: list[tuple[str, float]] = []
    verb = "|".join(BELOW_VERBS + ABOVE_VERBS)
    patterns = (
        rf"({verb})\s*(?:US\$)?\s*({NUM})",
        rf"(?:US\$)?\s*({NUM})\s*({verb})",
    )
    for idx, pat in enumerate(patterns):
        for m in re.finditer(pat, text):
            if idx == 0:
                word, num = m.group(1), m.group(2)
            else:
                num, word = m.group(1), m.group(2)
            value = parse_num(num)
            if value is None:
                continue
            side = "below" if word in BELOW_VERBS else "above"
            levels.append((side, value))
    return levels


def invalidation_triggered(row: dict) -> tuple[str, str]:
    """Return (state, note) where state is triggered|held|unknown."""
    text = str(row.get("invalidation") or "").strip()
    if not text:
        return "unknown", "未写"
    close = row.get("close")
    if close is None:
        return "unknown", "无法核对"
    try:
        close_f = float(close)
    except (TypeError, ValueError):
        return "unknown", "无法核对"
    levels = parse_invalidation_levels(text)
    if not levels:
        return "unknown", "无法核对"
    fired: list[str] = []
    for side, value in levels:
        if side == "below" and close_f < value:
            fired.append(f"跌破 {money_or_points(row, value)}")
        if side == "above" and close_f >= value:
            fired.append(f"站上 {money_or_points(row, value)}")
    if fired:
        return "triggered", "已触发（" + "；".join(fired) + "）"
    return "held", "未触发"


def money_or_points(row: dict, value: float) -> str:
    if norm_ticker(str(row.get("ticker", ""))) == MACRO_TICKER:
        return f"{value:.2f}"
    return money(value)


def week_outcome(row: dict) -> tuple[str, str]:
    result = str(row.get("result") or "unscored")
    close = row.get("close")
    chg = row.get("close_chg_pct")
    bits: list[str] = []
    if close is not None:
        close_s = (
            f"{float(close):.2f}"
            if norm_ticker(str(row.get("ticker", ""))) == MACRO_TICKER
            else money(float(close))
        )
        chg_s = pct_points(float(chg)) if chg is not None else "—"
        bits.append(f"收盘 {close_s}（{chg_s}）")
    inv_state, inv_note = invalidation_triggered(row)
    bits.append(f"失效信号：{inv_note}")
    explain = "；".join(bits) if bits else "失效信号：无法核对"
    if result not in ("hit", "miss") or close is None:
        return "未验证", explain if bits else "缺收盘"
    if inv_state == "unknown":
        return "未验证", explain
    if inv_state == "triggered":
        return "失效", explain
    if result == "hit":
        return "验证", explain
    return "未验证", explain


def cmd_week(args: argparse.Namespace) -> int:
    path: Path = args.log
    brief = parse_day(args.date)
    days = week_days(brief)
    if not days:
        print("no_change: no US trading days in this week")
        return 0
    day_set = {d.isoformat() for d in days}
    start, end = days[0], days[-1]
    if not path.is_file():
        print("no_change: empty log")
        return 0
    rows = [r for r in load_rows(path) if r.get("date") in day_set]
    if not rows:
        print(f"no_change: no predictions for {start.isoformat()}–{end.isoformat()}")
        return 0
    rows.sort(
        key=lambda r: (
            str(r.get("date") or ""),
            BOT_ORDER.get(row_bot(r), 9),
            0 if norm_ticker(str(r.get("ticker", ""))) == MACRO_TICKER else 1,
            norm_ticker(str(r.get("ticker", ""))),
        )
    )
    print(f"## 本周判断对账（{start.isoformat()}–{end.isoformat()}，规则 v1）")
    print("| 日期 | Bot | 标的 | 判断 | 结果 | 说明 |")
    print("|---|---|---|---|---|---|")
    counts: dict[str, list[int]] = {b: [0, 0] for b in BOTS}
    for row in rows:
        outcome, explain = week_outcome(row)
        bot = row_bot(row)
        if bot in counts and outcome != "未验证":
            counts[bot][1] += 1
            if outcome == "验证":
                counts[bot][0] += 1
        print(
            "| "
            + " | ".join(
                [
                    str(row.get("date") or ""),
                    bot_label(bot),
                    str(row.get("ticker") or ""),
                    str(row.get("direction") or ""),
                    outcome,
                    explain,
                ]
            )
            + " |"
        )
    parts: list[str] = []
    for bot in BOTS:
        hit, total = counts[bot]
        if total == 0:
            if bot in ("gemini", "baseline"):
                continue  # added parties: show only when they have rows, so the original three-bot line is unchanged
            parts.append(f"{BOT_LABEL[bot]} —")
        else:
            parts.append(f"{BOT_LABEL[bot]} {hit}/{total}")
    print("命中率：" + "；".join(parts) + "（分母不含未验证）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pre-market prediction log (append / score / card / ingest / week)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_shared(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--date", default=None, help="US/Eastern brief date (YYYY-MM-DD); default is today in America/New_York")
        sp.add_argument("--log", type=Path, default=DEFAULT_LOG, help="jsonl path; default is daily/pred-log.jsonl")
        sp.add_argument("--data-dir", type=Path, default=DEFAULT_DATA, dest="data_dir")

    ap = sub.add_parser("append", help="Append today's direction call; no-op if that ticker/date exists")
    add_shared(ap)
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--direction", required=True, choices=list(DIRECTIONS))
    ap.add_argument("--prior-close", required=True, type=float, dest="prior_close")
    ap.add_argument("--premarket", required=True, type=float)
    ap.add_argument("--asof-et", required=True, dest="asof_et")
    ap.add_argument("--source", required=True)
    ap.add_argument("--confidence", default="未给")
    ap.add_argument("--bot", default=None, choices=list(BOTS))
    ap.add_argument("--kind", default=None, choices=("macro", "stock"))
    ap.add_argument("--invalidation", default=None)
    ap.add_argument("--in-sample", action="store_true", dest="in_sample", help="mark a backfilled reference row (not used for pass/fail)")

    sc = sub.add_parser("score", help="Score the previous US trading day's calls")
    add_shared(sc)
    sc.add_argument("--close", action="append", default=[], help="TICKER=price when no official csv row exists; repeatable")
    sc.add_argument("--prior", action="append", default=[], help="TICKER=prior close for rows that lack prior_close; repeatable")

    cd = sub.add_parser("card", help="Print the scorecard for the previous US trading day")
    add_shared(cd)

    ing = sub.add_parser("ingest", help="Ingest calls from notes by bot; Desk does not write the log itself")
    add_shared(ing)
    ing.add_argument("--bot", required=True, choices=list(BOTS))
    ing.add_argument("--root", type=Path, default=ROOT, help="team folder; default is $TEAM_ROOT or the repo root")

    wk = sub.add_parser("week", help="Print last US trading week's 验证/未验证/失效 table")
    add_shared(wk)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.date:
        args.date = default_today()
    if args.cmd == "append":
        return cmd_append(args)
    if args.cmd == "score":
        return cmd_score(args)
    if args.cmd == "card":
        return cmd_card(args)
    if args.cmd == "ingest":
        return cmd_ingest(args)
    if args.cmd == "week":
        return cmd_week(args)
    raise SystemExit(f"error: unknown command {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
