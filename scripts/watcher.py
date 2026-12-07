#!/usr/bin/env python3
"""Zero-token market watcher. Polls Yahoo chart + Yahoo RSS + SEC EDGAR 8-K on a
New York clock and wakes a downstream agent (via a webhook you configure) only when a hit passes
thresholds. Stdlib only. Config: scripts/watcher.config.json.

Modes:  --once (one cycle)  --dry-run (no POST, no state/alert writes)
        --force (ignore trading-hours window)  --selftest (offline checks)
Secrets: scripts/state/.webhook = {"url": "...", "headers": {...}}; never logged.
"""
import argparse, datetime as dt, hashlib, json, os, re, sys, time
import urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
MYT = ZoneInfo("Asia/Kuala_Lumpur")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ROOT = os.environ.get("TEAM_ROOT") or ROOT
STATE = os.environ.get("WATCHER_STATE_DIR") or os.path.join(HERE, "state")
LOGS = os.environ.get("WATCHER_LOG_DIR") or os.path.join(HERE, "logs")
CONFIG = os.environ.get("WATCHER_CONFIG") or os.path.join(HERE, "watcher.config.json")
QUEUE = os.path.join(STATE, "digest-queue.json")

# NYSE full-day closures and 13:00 ET early closes (verify yearly at nyse.com).
HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
EARLY_CLOSE = {"2026-11-27", "2026-12-24", "2027-11-26"}
PRICE_KINDS = {"move", "volume", "vix"}

DRY = False


def now_et():
    return dt.datetime.now(NY)


def log(msg):
    t = now_et()
    line = f"{t:%Y-%m-%d %H:%M:%S} ET | {msg}"
    try:
        print(line, flush=True)
    except (BrokenPipeError, OSError):
        pass
    if not DRY:
        os.makedirs(LOGS, exist_ok=True)
        with open(os.path.join(LOGS, f"watcher-{t:%Y-%m-%d}.log"), "a") as f:
            f.write(line + "\n")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    if DRY:
        return
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------- calendar ----------
def is_trading_day(d):
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def windows_for(d, cfg):
    """Return [(start_dt, end_dt, every_min)] for date d, shrunk on early-close days."""
    out = []
    for w in cfg["windows"]:
        s = dt.datetime.combine(d, dt.time.fromisoformat(w["start"]), NY)
        e = dt.datetime.combine(d, dt.time.fromisoformat(w["end"]), NY)
        if d.isoformat() in EARLY_CLOSE:
            close = dt.datetime.combine(d, dt.time(13, 0), NY)
            shift = dt.datetime.combine(d, dt.time(16, 0), NY) - close
            if s >= dt.datetime.combine(d, dt.time(16, 0), NY):
                s, e = s - shift, e - shift
            elif e > close:
                e = close
        out.append((s, e, int(w["every_min"])))
    return out


def current_window(t, cfg):
    if not is_trading_day(t.date()):
        return None
    for s, e, every in windows_for(t.date(), cfg):
        if s <= t < e:
            return (s, e, every)
    return None


def session_elapsed_min(t):
    d = t.date()
    open_ = dt.datetime.combine(d, dt.time(9, 30), NY)
    close = dt.datetime.combine(d, dt.time(13 if d.isoformat() in EARLY_CLOSE else 16, 0), NY)
    if t <= open_:
        return 0, (close - open_).total_seconds() / 60
    return (min(t, close) - open_).total_seconds() / 60, (close - open_).total_seconds() / 60


# ---------- universe ----------
def read_file(name):
    try:
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def universe(cfg):
    core = list(cfg["core"])
    m = re.search(r"^Core:\s*(.+)$", read_file("watchlist.md"), re.M)
    if m:
        core = [x.strip().upper() for x in m.group(1).split(",") if x.strip()]
    held = sorted(set(re.findall(r"\bUS\.([A-Z]{1,6})\b", read_file("positions.md"))))
    tickers = []
    for t in core + held + list(cfg["extra"]):
        if t not in tickers:
            tickers.append(t)
    return tickers, set(core), set(held)


# ---------- http ----------
def http_get(url, cfg):
    req = urllib.request.Request(url, headers={"User-Agent": cfg["user_agent"]})
    with urllib.request.urlopen(req, timeout=cfg["http_timeout"]) as r:
        return r.read()


def yahoo_chart(sym, cfg, interval="5m", rng="1d"):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?interval={interval}&range={rng}&includePrePost=true")
    return json.loads(http_get(url, cfg))["chart"]["result"][0]


def prior_trading_day(d):
    """ISO date or date -> previous NYSE trading day as ISO date."""
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    d -= dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d.isoformat()


def prior_bar_from_daily(r, today):
    """Last (iso_date, close) strictly before `today`, or (None, None).

    Daily bars include early-close sessions and omit full holidays and
    weekends. A partial bar for `today` itself is ignored.
    """
    prev_d, prev_c = None, None
    q = (r.get("indicators", {}).get("quote", [{}])[0].get("close") or [])
    for ts, c in zip(r.get("timestamp", []), q):
        if c is None:
            continue
        d = dt.datetime.fromtimestamp(ts, NY).date().isoformat()
        if d < today:
            prev_d, prev_c = d, c
    return prev_d, prev_c


def prior_close_from_daily(r, today):
    """Last regular-session close strictly before ISO date `today`, or None."""
    return prior_bar_from_daily(r, today)[1]


def reliable_prior_close(r, today):
    """Return (close, None) if the last daily bar is the previous trading day.

    Otherwise return (None, reason). Never fall back to 1d/5m chart meta:
    those fields can lag an early-close session after a holiday weekend.
    """
    prev_d, prev_c = prior_bar_from_daily(r, today)
    expected = prior_trading_day(today)
    if prev_c is not None and prev_d == expected:
        return prev_c, None
    return None, f"date {prev_d or 'none'} != previous trading day {expected}"


def quote(sym, cfg, today=None, daily=None, prev=None):
    r = yahoo_chart(sym, cfg)
    m = r["meta"]
    closes = [c for c in (r.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
    last = closes[-1] if closes else m.get("regularMarketPrice")
    if prev is None and daily is not None:
        prev, _ = reliable_prior_close(daily, today or now_et().date().isoformat())
    # No meta previousClose / chartPreviousClose fallback.
    return {"price": last, "prev": prev, "volume": m.get("regularMarketVolume")}


def daily_stats(sym, cfg, cache, today):
    """Return (avg_20d_volume, prior_close, miss_reason).

    prior_close is set only when its bar date equals the previous trading day.
    A failed daily fetch or a date mismatch leaves prior_close as None and
    sets miss_reason. Unreliable values are not cached.
    """
    vol_key = f"{today}|{sym}"
    prev_key = f"{today}|{sym}|prev"
    cached_prev = cache.get(prev_key)
    if vol_key in cache and isinstance(cached_prev, dict) and cached_prev.get("date") == prior_trading_day(today) and cached_prev.get("close") is not None:
        return cache[vol_key], cached_prev["close"], None
    try:
        r = yahoo_chart(sym, cfg, interval="1d", rng="2mo")
    except Exception as e:
        return cache.get(vol_key), None, f"daily fetch failed: {type(e).__name__}"
    vols = []
    for ts, v in zip(r.get("timestamp", []), r["indicators"]["quote"][0].get("volume", [])):
        if v and dt.datetime.fromtimestamp(ts, NY).date().isoformat() < today:
            vols.append(v)
    avg = sum(vols[-20:]) / len(vols[-20:]) if vols else None
    cache[vol_key] = avg
    prev, reason = reliable_prior_close(r, today)
    if prev is not None:
        cache[prev_key] = {"close": prev, "date": prior_trading_day(today)}
    return avg, prev, reason


def avg_volume_20d(sym, cfg, cache, today):
    return daily_stats(sym, cfg, cache, today)[0]


def note_prev_miss(st, sym, reason, t, cfg):
    """Log an unreliable prior close once per ticker per day. Skip price alerts.

    After 3 consecutive misses the same day, append one line to the Desk
    alert file and record the key in nowake_logged and keys so it never
    triggers a wake or increments wakes.
    """
    rec = st.setdefault("prev_miss", {}).setdefault(sym, {"streak": 0, "logged": False, "flagged": False})
    rec["streak"] = rec.get("streak", 0) + 1
    rec["reason"] = reason
    if not rec.get("logged"):
        log(f"prior close unavailable: {sym} ({reason}); no price alerts this cycle")
        rec["logged"] = True
    if rec["streak"] >= 3 and not rec.get("flagged"):
        rec["flagged"] = True
        hit = {"ticker": sym, "kind": "prev_miss", "bucket": "unavailable",
               "detail": f"prior close unavailable for {rec['streak']} consecutive cycles ({reason})",
               "url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(sym)}/"}
        hit["key"] = make_key(t.date().isoformat(), hit)
        append_alerts([hit], cfg, t)
        st.setdefault("nowake_logged", []).append(hit["key"])
        st.setdefault("keys", {})[hit["key"]] = t.isoformat()
        log(f"prior close flagged for Desk: {hit['key']} (logged, no wake)")


def clear_prev_miss_streak(st, sym):
    rec = st.get("prev_miss", {}).get(sym)
    if rec:
        rec["streak"] = 0


# ---------- detectors ----------
def move_threshold(sym, cfg):
    lev = cfg["leverage"].get(sym)
    if lev:
        return cfg["move_pct_stock"] * lev
    if sym in cfg["index_like"]:
        return cfg["move_pct_index"]
    return cfg["move_pct_stock"]


def move_bucket(pct, threshold):
    """0 = below threshold; +/-1 = first step, +/-2 = second step..."""
    n = int(abs(pct) // threshold)
    return n if pct >= 0 else -n


def price_hits(sym, q, cfg, t, avg_vol):
    hits = []
    if not q.get("price") or not q.get("prev"):
        return hits
    pct = (q["price"] / q["prev"] - 1) * 100
    thr = move_threshold(sym, cfg)
    b = move_bucket(pct, thr)
    if b:
        hits.append({"ticker": sym, "kind": "move", "bucket": b, "pct": round(pct, 2),
                     "price_usd": round(q["price"], 4), "prev_close_usd": q["prev"],
                     "detail": f"{pct:+.2f}% vs prior close US${q['prev']} (now US${q['price']:.2f}; threshold {thr}%)",
                     "url": f"https://finance.yahoo.com/quote/{sym}/"})
    elapsed, total = session_elapsed_min(t)
    if avg_vol and q.get("volume") and elapsed >= cfg["volume_min_minutes"]:
        ratio = q["volume"] / (avg_vol * elapsed / total)
        if ratio >= cfg["volume_ratio"]:
            hits.append({"ticker": sym, "kind": "volume", "bucket": int(ratio), "ratio": round(ratio, 2),
                         "detail": f"volume {q['volume']:,} = {ratio:.1f}x time-scaled 20d avg",
                         "url": f"https://finance.yahoo.com/quote/{sym}/"})
    return hits


def vix_hits(q, cfg):
    if not q.get("price") or not q.get("prev"):
        return []
    pct = (q["price"] / q["prev"] - 1) * 100
    hits = []
    b = move_bucket(pct, cfg["vix_jump_pct"])
    if b > 0:
        hits.append({"ticker": "VIX", "kind": "vix", "bucket": f"jump{b}", "pct": round(pct, 2),
                     "detail": f"VIX {q['price']:.2f} ({pct:+.2f}%)", "url": "https://finance.yahoo.com/quote/%5EVIX/"})
    if q["price"] >= cfg["vix_level"] > q["prev"]:
        hits.append({"ticker": "VIX", "kind": "vix", "bucket": f"level{int(cfg['vix_level'])}", "pct": round(pct, 2),
                     "detail": f"VIX crossed {cfg['vix_level']}: {q['price']:.2f}", "url": "https://finance.yahoo.com/quote/%5EVIX/"})
    return hits


def kw_match(text, cfg):
    low = " " + text.lower() + " "
    return [k for k in cfg["news_keywords"] if k in low]


def parse_rss(xml_bytes, sym, cfg, t):
    hits = []
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = it.findtext("description") or ""
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(NY)
        except (TypeError, ValueError):
            continue
        if (t - pub).total_seconds() > cfg["news_max_age_hours"] * 3600:
            continue
        kws = kw_match(title + " " + desc, cfg)
        if kws and link:
            hits.append({"ticker": sym, "kind": "news", "bucket": hashlib.sha1(link.encode()).hexdigest()[:10],
                         "detail": f"{title} [kw: {', '.join(kws[:3])}; {pub:%H:%M} ET]", "url": link})
    return hits


def parse_edgar(xml_bytes, sym, cfg, t):
    if b"<feed" not in xml_bytes[:500]:
        return []  # no EDGAR company for this symbol (ETF / unknown ticker)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    hits = []
    root = ET.fromstring(xml_bytes)
    for e in root.findall("a:entry", ns):
        upd = e.findtext("a:updated", default="", namespaces=ns)
        link_el = e.find("a:link", ns)
        link = link_el.get("href") if link_el is not None else ""
        title = e.findtext("a:title", default="", namespaces=ns)
        try:
            when = dt.datetime.fromisoformat(upd).astimezone(NY)
        except ValueError:
            continue
        if when.date() != t.date() or not link:
            continue
        hits.append({"ticker": sym, "kind": "filing", "bucket": hashlib.sha1(link.encode()).hexdigest()[:10],
                     "detail": f"SEC {title.strip()} ({when:%H:%M} ET)", "url": link})
    return hits


# ---------- noise control ----------
RANK = {"move": 0, "vix": 1, "filing": 2, "news": 3, "volume": 4}


def trim_hits(hits, cfg):
    """Drop volume hits where the ticker already has a move hit, keep at most
    news_per_ticker news items per ticker, rank held/core first, cap the list."""
    moved = {h["ticker"] for h in hits if h["kind"] == "move"}
    out, news_n = [], {}
    for h in hits:
        if h["kind"] == "volume" and h["ticker"] in moved:
            continue
        if h["kind"] == "news":
            news_n[h["ticker"]] = news_n.get(h["ticker"], 0) + 1
            if news_n[h["ticker"]] > cfg.get("news_per_ticker", 3):
                continue
        out.append(h)
    out.sort(key=lambda h: (not (h.get("held") or h.get("core")), RANK.get(h["kind"], 9)))
    return out[: cfg.get("max_hits_per_wake", 25)]


# ---------- dedupe / cooldown / cap ----------
def make_key(date, h):
    return f"{date}|{h['ticker']}|{h['kind']}|{h['bucket']}"


def deeper(new_b, old_b):
    try:
        return abs(int(new_b)) > abs(int(old_b))
    except (TypeError, ValueError):
        return False


def filter_new(hits, st, t, cfg, known_text):
    """Apply dedupe keys, url-in-alert-files check, and cooldown. Pure except reading st."""
    date = t.date().isoformat()
    out = []
    for h in hits:
        h["key"] = make_key(date, h)
        if h["key"] in st["keys"] or h["key"] in known_text:
            continue
        if h["kind"] in ("news", "filing") and h["url"] in known_text:
            continue
        if h["kind"] in PRICE_KINDS:
            last = st["cooldown"].get(f"{h['ticker']}|{h['kind']}")
            if last:
                age = (t - dt.datetime.fromisoformat(last["ts"])).total_seconds() / 60
                if age < cfg["cooldown_minutes"] and not deeper(h["bucket"], last["bucket"]):
                    continue
        out.append(h)
    return out


def load_state(today):
    st = load_json(os.path.join(STATE, "state.json"), {})
    if st.get("date") != today:
        st = {"date": today, "keys": {}, "cooldown": st.get("cooldown", {}), "wakes": 0,
              "nowake_logged": [], "last_news": None, "digest_sent": False, "prev_miss": {}}
    st.setdefault("prev_miss", {})
    return st


def alerts_path(cfg):
    return os.path.join(ROOT, "alerts-desk.md" if cfg.get("trial", True) else "alerts-sent.md")


def append_alerts(hits, cfg, t):
    if DRY:
        return
    p = alerts_path(cfg)
    new = not os.path.exists(p)
    with open(p, "a", encoding="utf-8") as f:
        if new:
            f.write("# Desk watcher alerts (trial; dedupe log)\n\n格式：日期 时间(美东) | 代码 | 事件 | 来源 | key\n\n")
        for h in hits:
            f.write(f"{t:%Y-%m-%d %H:%M} ET | {h['ticker']} | {h['kind']}: {h['detail']} | {h['url']} | key={h['key']}\n")


def post_webhook(payload):
    cfgw = load_json(os.path.join(STATE, ".webhook"), None)
    if not cfgw or not cfgw.get("url"):
        return None  # no webhook configured
    headers = {"Content-Type": "application/json"}
    if cfgw.get("key"):
        headers["Authorization"] = "Bearer " + cfgw["key"]
        headers["X-Automation-Key"] = cfgw["key"]
    headers.update(cfgw.get("headers") or {})
    req = urllib.request.Request(cfgw["url"], data=json.dumps(payload, ensure_ascii=False).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # network error; never echo headers
        log(f"webhook error: {type(e).__name__}")
        return 0


# ---------- cycle ----------
def cycle(cfg, force=False):
    t = now_et()
    today = t.date().isoformat()
    if not force and not current_window(t, cfg):
        log("outside window: no_change")
        return []
    st = load_state(today)
    cache = load_json(os.path.join(STATE, "volcache.json"), {})
    cache = {k: v for k, v in cache.items() if k.startswith(today)}
    tickers, core, held = universe(cfg)
    hits, errors = [], []
    for sym in tickers:
        try:
            av, prev, reason = daily_stats(sym, cfg, cache, today)
            if prev is None:
                note_prev_miss(st, sym, reason or "prior close unavailable", t, cfg)
                continue
            clear_prev_miss_streak(st, sym)
            q = quote(sym, cfg, today=today, prev=prev)
            hits += price_hits(sym, q, cfg, t, av)
        except Exception as e:
            errors.append(f"{sym}:{type(e).__name__}")
    try:
        _, vix_prev, vix_reason = daily_stats("^VIX", cfg, cache, today)
        if vix_prev is None:
            note_prev_miss(st, "^VIX", vix_reason or "prior close unavailable", t, cfg)
        else:
            clear_prev_miss_streak(st, "^VIX")
            hits += vix_hits(quote("^VIX", cfg, today=today, prev=vix_prev), cfg)
    except Exception as e:
        errors.append(f"VIX:{type(e).__name__}")
    last_news = st.get("last_news")
    if force or not last_news or (t - dt.datetime.fromisoformat(last_news)).total_seconds() >= 900:
        for sym in sorted(core | held):
            try:
                hits += parse_rss(http_get(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US", cfg), sym, cfg, t)
            except Exception as e:
                errors.append(f"rss {sym}:{type(e).__name__}")
            if sym in cfg["leverage"] or sym in cfg["index_like"]:
                continue
            try:
                hits += parse_edgar(http_get(f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={sym}&type=8-K&count=10&output=atom", cfg), sym, cfg, t)
            except Exception as e:
                errors.append(f"edgar {sym}:{type(e).__name__}")
        st["last_news"] = t.isoformat()
    save_json(os.path.join(STATE, "volcache.json"), cache)
    for h in hits:
        h["core"], h["held"] = h["ticker"] in core, h["ticker"] in held
    hits = trim_hits(hits, cfg)
    known = read_file("alerts-desk.md") + read_file("alerts-sent.md")
    new = filter_new(hits, st, t, cfg, known)
    log(f"cycle: tickers={len(tickers)} raw_hits={len(hits)} new={len(new)} wakes_today={st['wakes']} errors={len(errors)}"
        + (f" [{', '.join(errors[:8])}]" if errors else ""))
    for h in new:
        log(f"HIT {h['key']} | {h['detail']} | {h['url']}")
    imm = in_immediate(t, cfg)
    dtime = digest_time(t, cfg)
    q = load_queue(today)
    if not imm:
        queued_keys = {h["key"] for h in q["hits"]}
        add = [h for h in new if h["key"] not in queued_keys]
        if t < dtime:
            q["hits"] += add
            log(f"outside immediate window: queued {len(add)} for {dtime:%H:%M} ET digest (queue={len(q['hits'])})")
        else:
            q["hits"] += [dict(h, late=True) for h in add]
            log(f"after digest time: {len(add)} hits carried to the next 08:50 ET wake")
    if DRY:
        log("dry-run: no webhook, no state, queue or alert writes"
            + ("" if imm else f"; would queue for {dtime:%H:%M} ET digest"))
        return new
    if imm:
        new = open_flush(q, new, st)
        # keep one wake reserved for the digest
        if st["wakes"] >= cfg["max_wakes_per_day"] - 1:
            q["hits"] += [h for h in new if h["key"] not in {x["key"] for x in q["hits"]}]
            log(f"immediate wake cap reached ({st['wakes']}); {len(new)} hits moved to digest queue")
        else:
            send(new, "immediate", st, cfg, t)
    if t >= dtime and not st.get("digest_sent"):
        batch = [h for h in q["hits"] if h["key"] not in st["keys"]]
        if batch:
            send(trim_hits(batch, dict(cfg, max_hits_per_wake=40)), "digest", st, cfg, t)
        else:
            log("digest: nothing queued; no wake")
        st["digest_sent"] = True
        q["hits"] = []
    save_json(QUEUE, q)
    save_json(os.path.join(STATE, "state.json"), st)
    return new


def in_immediate(t, cfg):
    w = cfg.get("immediate_window", {"start": "08:50", "end": "11:00"})
    s = dt.datetime.combine(t.date(), dt.time.fromisoformat(w["start"]), NY)
    e = dt.datetime.combine(t.date(), dt.time.fromisoformat(w["end"]), NY)
    return s <= t < e


def digest_time(t, cfg):
    hh = dt.time.fromisoformat(cfg.get("digest_time", "16:15"))
    d = dt.datetime.combine(t.date(), hh, NY)
    if t.date().isoformat() in EARLY_CLOSE:
        d -= dt.timedelta(hours=3)
    return d


def load_queue(today):
    """Same-day queue; on a new day keep only hits that arrived after the previous digest (late=True) so the 08:50 ET wake delivers them."""
    q = load_json(QUEUE, {})
    if q.get("date") == today:
        return q
    return {"date": today, "hits": [h for h in q.get("hits", []) if h.get("late")]}


def open_flush(q, new, st):
    """First immediate-window cycle of the day: add queued pre-market and carried after-hours hits to the immediate wake."""
    if st.get("open_flushed"):
        return new
    st["open_flushed"] = True
    have = {h["key"] for h in new}
    pend = [h for h in q["hits"] if h["key"] not in st["keys"] and h["key"] not in have]
    q["hits"] = []
    return new + pend


def send(hits, mode, st, cfg, t):
    payload = {"source": "market-team-watcher", "version": 1, "mode": mode, "trial": bool(cfg.get("trial", True)),
               "sent_at_et": t.isoformat(timespec="seconds"), "sent_at_myt": t.astimezone(MYT).isoformat(timespec="seconds"),
               "wake_number_today": st["wakes"] + 1, "max_wakes_per_day": cfg["max_wakes_per_day"],
               "alerts_file": os.path.relpath(alerts_path(cfg), ROOT), "hits": hits}
    status = post_webhook(payload)
    if status is None:
        fresh = [h for h in hits if h["key"] not in st["nowake_logged"]]
        st["nowake_logged"] += [h["key"] for h in fresh]
        log(f"no webhook configured (scripts/state/.webhook): {len(fresh)} {mode} hits logged, not woken, not appended")
        return
    for h in hits:
        st["keys"][h["key"]] = t.isoformat()
        if h["kind"] in PRICE_KINDS:
            st["cooldown"][f"{h['ticker']}|{h['kind']}"] = {"ts": t.isoformat(), "bucket": h["bucket"]}
    if 200 <= status < 300:
        st["wakes"] += 1
        append_alerts(hits, cfg, t)
        log(f"woke Desk ({mode}, HTTP {status}); appended {len(hits)} to {os.path.basename(alerts_path(cfg))}")
    else:  # one try, no retry: park the payload for Desk to drain on its next wake
        with open(os.path.join(STATE, "failed-posts.jsonl"), "a") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        log(f"webhook failed (HTTP {status}); payload parked in state/failed-posts.jsonl")


def heartbeat():
    if not DRY:
        with open(os.path.join(STATE, "heartbeat"), "w") as f:
            f.write(now_et().isoformat(timespec="seconds") + "\n")


def daemon(cfg):
    log("watcher daemon start")
    last_slot = None
    while True:
        heartbeat()
        t = now_et()
        w = current_window(t, cfg)
        if w:
            s, _, every = w
            slot = int((t - s).total_seconds() // (every * 60))
            if (s, slot) != last_slot:
                last_slot = (s, slot)
                try:
                    cycle(load_json(CONFIG, cfg))
                except Exception as e:
                    log(f"cycle crashed: {type(e).__name__}: {e}")
        time.sleep(30)


# ---------- self-test (offline) ----------
def selftest():
    cfg = load_json(CONFIG, {})
    d = dt.date
    # carry-over and open flush (v2)
    q = {"date": "2026-12-07", "hits": [{"key": "a", "late": True}, {"key": "b"}]}
    st = {"keys": {}}
    new = open_flush(q, [{"key": "n"}], st)
    assert [h["key"] for h in new] == ["n", "a", "b"] and q["hits"] == [] and st["open_flushed"]
    assert open_flush({"hits": [{"key": "z"}]}, [{"key": "n"}], st) == [{"key": "n"}]
    assert not is_trading_day(d(2026, 11, 26)) and is_trading_day(d(2026, 11, 27))
    assert not is_trading_day(d(2027, 3, 26)) and not is_trading_day(d(2026, 11, 28))
    assert prior_trading_day("2026-11-30") == "2026-11-27"
    assert prior_trading_day("2026-11-27") == "2026-11-25"
    assert prior_trading_day("2026-11-23") == "2026-11-20"
    assert prior_trading_day("2026-01-02") == "2025-12-31"
    w = windows_for(d(2026, 11, 27), cfg)
    assert w[1][1].hour == 13 and w[2][0].hour == 13 and w[2][1].hour == 14, w
    t = dt.datetime(2026, 11, 24, 10, 0, tzinfo=NY)
    assert current_window(t, cfg)[2] == 5
    assert current_window(dt.datetime(2026, 11, 24, 18, 0, tzinfo=NY), cfg) is None
    # DST: 07:35 ET is 20:35 MYT in winter, 19:35 MYT in summer
    assert dt.datetime(2027, 4, 1, 7, 35, tzinfo=NY).astimezone(MYT).hour == 19
    assert move_threshold("SOXL", cfg) == 9.0 and move_threshold("QQQ", cfg) == 2.0 and move_threshold("NVDA", cfg) == 3.0
    assert move_bucket(-6.2, 3) == -2 and move_bucket(2.9, 3) == 0
    h = price_hits("NVDA", {"price": 155.0, "prev": 165.05, "volume": 100_000_000}, cfg, t, 150_000_000)
    kinds = {x["kind"] for x in h}
    assert kinds == {"move", "volume"}, h
    assert vix_hits({"price": 30.5, "prev": 26.6}, cfg)
    st = {"keys": {}, "cooldown": {}}
    hit = {"ticker": "NVDA", "kind": "move", "bucket": -2, "detail": "x", "url": "u"}
    assert len(filter_new([dict(hit)], st, t, cfg, "")) == 1
    st["cooldown"]["NVDA|move"] = {"ts": (t - dt.timedelta(minutes=30)).isoformat(), "bucket": -2}
    assert filter_new([dict(hit)], st, t, cfg, "") == []          # cooldown
    assert len(filter_new([dict(hit, bucket=-3)], st, t, cfg, "")) == 1  # deeper bucket passes
    st["cooldown"]["NVDA|move"]["ts"] = (t - dt.timedelta(minutes=95)).isoformat()
    assert len(filter_new([dict(hit)], st, t, cfg, "")) == 1      # cooldown expired
    st["keys"]["2026-11-24|NVDA|move|-2"] = t.isoformat()
    assert filter_new([dict(hit)], st, t, cfg, "") == []          # same key today
    news = {"ticker": "NVDA", "kind": "news", "bucket": "abc", "detail": "x", "url": "https://n/1"}
    assert filter_new([news], {"keys": {}, "cooldown": {}}, t, cfg, "... https://n/1 ...") == []
    rss = b"""<rss><channel><item><title>NVIDIA faces new export control probe</title><link>https://n/2</link>
<description></description><pubDate>Tue, 24 Nov 2026 14:30:00 +0000</pubDate></item>
<item><title>Old story downgrade</title><link>https://n/3</link><pubDate>Mon, 23 Nov 2026 10:00:00 +0000</pubDate></item></channel></rss>"""
    r = parse_rss(rss, "NVDA", cfg, t)
    assert len(r) == 1 and r[0]["url"] == "https://n/2", r
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>8-K - Current report</title>
<link href="https://sec/1"/><updated>2026-11-24T08:01:00-05:00</updated></entry>
<entry><title>8-K</title><link href="https://sec/0"/><updated>2026-11-20T08:01:00-05:00</updated></entry></feed>"""
    assert [x["url"] for x in parse_edgar(atom, "NVDA", cfg, t)] == ["https://sec/1"]
    many = [{"ticker": "NVDA", "kind": "news", "bucket": str(i), "core": True} for i in range(5)]
    many += [{"ticker": "NVDA", "kind": "move", "bucket": -2, "core": True}, {"ticker": "NVDA", "kind": "volume", "bucket": 3, "core": True}]
    tr = trim_hits(many, cfg)
    assert tr[0]["kind"] == "move" and sum(x["kind"] == "news" for x in tr) == 3 and not any(x["kind"] == "volume" for x in tr)
    assert parse_edgar(b"<html>no</html>", "ABC", cfg, t) == []
    assert in_immediate(dt.datetime(2026, 11, 24, 8, 50, tzinfo=NY), cfg)
    assert not in_immediate(dt.datetime(2026, 11, 24, 11, 0, tzinfo=NY), cfg)
    assert digest_time(t, cfg).hour == 16 and digest_time(dt.datetime(2026, 11, 27, 9, 0, tzinfo=NY), cfg).hour == 13
    w2 = [x for x in windows_for(d(2026, 11, 24), cfg) if x[0] <= dt.datetime(2026, 11, 24, 16, 15, tzinfo=NY) < x[1]]
    assert w2, "16:15 digest slot must fall inside a polling window"
    print("selftest: all checks passed")


def main():
    global DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="run even outside the trading window")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    DRY = a.dry_run
    os.makedirs(STATE, exist_ok=True)
    cfg = load_json(CONFIG, None)
    if cfg is None:
        sys.exit("missing or invalid watcher.config.json")
    if a.once:
        heartbeat()
        cycle(cfg, force=a.force)
    else:
        daemon(cfg)


if __name__ == "__main__":
    main()
