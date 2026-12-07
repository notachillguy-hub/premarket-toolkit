#!/usr/bin/env python3
"""Write scripts/state/.webhook (chmod 600) from JSON on stdin: {"url": "...", "key": "..."}.
Optional "headers": {...}. Prints only 'ok' (or an error without echoing values)."""
import json, os, sys

PATH = os.path.join(os.environ.get("WATCHER_STATE_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "state"), ".webhook")
try:
    d = json.loads(sys.stdin.read())
    assert isinstance(d, dict) and str(d.get("url", "")).startswith("https://")
    assert d.get("key") or d.get("headers")
except Exception:
    sys.exit("error: expected JSON {\"url\": \"https://...\", \"key\": \"...\"} on stdin")
os.makedirs(os.path.dirname(PATH), exist_ok=True)
fd = os.open(PATH + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({k: d[k] for k in ("url", "key", "headers") if k in d}, f)
os.chmod(PATH + ".tmp", 0o600)
os.replace(PATH + ".tmp", PATH)
print("ok")
