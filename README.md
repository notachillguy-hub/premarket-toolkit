# premarket-toolkit

A small, deterministic, standard-library Python toolkit used by a multi-agent
[Grok Bot](https://grok.com/builders) research team for **US semiconductor / AI pre-market
prediction logging, scoring and alert watching**. The agents write notes; these scripts do the parts
that must give the same answer every time: market-calendar checks, an append-only prediction log,
next-day scoring against official closes, a fail-closed note checker, a zero-token alert watcher,
and a gap-rule fallback brief.

> **Research only. Not financial advice. No trading functions.** Nothing in this repository places,
> modifies or cancels orders, connects to a broker, or reads account data. All data in `scripts/tests/fixtures`
> is synthetic example data written for the tests.

## What is in here

| Script | What it does |
|---|---|
| `scripts/market_open.py` | NYSE session check (`OPEN` / `CLOSED <reason>`) for America/New_York, with 2026-2027 holidays and early closes. |
| `scripts/pred_log.py` | Append-only JSONL log of per-ticker direction calls (bullish / neutral / bearish); scores each row the next session against official closes; per-party daily cards and weekly hit rates. |
| `scripts/scorecard.py` | Scores several parties (the team, an independent model, and a simple pre-market gap rule) from per-day action files; prints a markdown review of the previous trading day or a weekly scorecard. |
| `scripts/check_notes.py` | Fail-closed checker for the structured pre-market notes (evidence labels, source links and times, gap and neutral rules, action grammar, secret-pattern scan). |
| `scripts/build_actions.py` | Compiles the notes' `CALLS:` / `ACTIONS:` lines and a user-supplied `positions.md` into the JSON that `scorecard.py` reads. |
| `scripts/fallback_brief.py` | Script-only brief from the gap rule when the main brief is missing. |
| `scripts/watcher.py` | Zero-token watcher: polls Yahoo chart data, Yahoo RSS and SEC EDGAR 8-K feeds on a New York clock and posts to a webhook **you** configure only when a threshold is crossed. |
| `scripts/set_webhook.py` | Writes the webhook config file (mode 600) from JSON on stdin; prints only `ok`. |

## Configuration (no hard-coded paths)

- `TEAM_ROOT`: working folder holding `daily/`, `positions.md`, `watchlist.md` (default: the repo root).
- `PRICE_DATA_DIR`: folder of `<TICKER>.csv` closes for `pred_log.py` (default: `scripts/data`).
- `WATCHER_CONFIG`, `WATCHER_STATE_DIR`, `WATCHER_LOG_DIR`: watcher config, state and log locations.
- `CHECK_NOTES_CONFIG`: optional JSON to override the example leveraged-product map and core ticker lists.
- The watcher webhook is stored only in `<state dir>/.webhook` (created by `set_webhook.py`, git-ignored).
  Never commit it. `positions.md`, `daily/`, state and logs are git-ignored too.

The tickers in `scripts/watcher.config.json` and in the check defaults are examples; replace them with your own watchlist.

## Run the tests

```bash
python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v
python3 scripts/watcher.py --selftest
python3 scripts/market_open.py --selftest
```

Requires Python 3.9+ (uses `zoneinfo`); no third-party packages. Tests use only the synthetic
fixtures in `scripts/tests/fixtures` and make no network calls.

## Not included

The author's private holdings checks, model-comparison runners that need API keys, and all real notes,
logs and prediction rows are deliberately left out of this public repository.

## License

MIT, see `LICENSE`.
