#!/usr/bin/env python3
"""
claude_usage_server.py — tiny stdlib HTTP server for the physical Claude Code
usage meter (Arduino UNO R4 WiFi + 1602 LCD + 12x8 LED matrix).

It shells out to `ccusage` to read Claude Code usage, computes a session
percentage (current 5-hour billing block) and a weekly percentage (current
calendar week), and serves them as JSON at:

    http://<mac-lan-ip>:8754/usage

Design notes
------------
* Percentages are computed from NON-CACHE tokens (inputTokens + outputTokens).
  ccusage's own `burnRate.tokensPerMinuteForIndicator` is computed the same way
  (it excludes cache-create and cache-read tokens), and that is the number that
  tracks Claude Code's `/usage` indicator. Cache-read tokens dominate
  `totalTokens` (often 95%+), so using totalTokens would make the meter swing
  wildly with cache behavior instead of tracking your real limit consumption.
* SESSION_LIMIT_TOKENS / WEEKLY_LIMIT_TOKENS live HERE (not in the .ino), so you
  calibrate by editing this file and restarting — no reflash. See --calibrate.
* Binds 0.0.0.0 so the Arduino on your LAN can reach it (not just localhost).
* Caches ccusage output for CACHE_TTL seconds so frequent polling from the
  Arduino doesn't spawn a ccusage process every time.
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# CALIBRATE THESE TWO. Run:  python3 claude_usage_server.py --calibrate S W
# where S and W are the % numbers Claude Code's /usage shows right now.
# ---------------------------------------------------------------------------
# Calibrated 2026-06-10 vs Claude Code /usage (Max 5x). Session uses a LINEAR fit
# (baseline + slope): Anthropic's session% starts ~3% (system prompt/context loaded
# at session start) then climbs SLOWER than raw non-cache tokens, so a plain
# proportional limit runs hot. Model:
#   session% = SESSION_OFFSET_PCT + 100 * tokens / SESSION_LIMIT_TOKENS
# Fit to readings (33k tok -> 5%) and (77k tok -> 8%). Weekly stays proportional.
SESSION_OFFSET_PCT   = float(os.environ.get("SESSION_OFFSET_PCT", 2.8))
SESSION_LIMIT_TOKENS = int(os.environ.get("SESSION_LIMIT_TOKENS", 1_460_000))
WEEKLY_LIMIT_TOKENS  = int(os.environ.get("WEEKLY_LIMIT_TOKENS",  5_300_000))

PORT       = int(os.environ.get("USAGE_PORT", 8754))
CACHE_TTL  = float(os.environ.get("USAGE_CACHE_TTL", 25))   # seconds
CCUSAGE_TIMEOUT = float(os.environ.get("CCUSAGE_TIMEOUT", 60))  # seconds

# ---------------------------------------------------------------------------

def ccusage_cmd():
    """Prefer a globally-installed ccusage; fall back to npx."""
    exe = shutil.which("ccusage")
    if exe:
        return [exe]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--yes", "ccusage"]
    raise RuntimeError("neither `ccusage` nor `npx` found on PATH")


def run_ccusage(args):
    cmd = ccusage_cmd() + args
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=CCUSAGE_TIMEOUT,
        env={**os.environ, "FORCE_COLOR": "0", "NO_COLOR": "1"},
    )
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} exited {out.returncode}: {out.stderr.strip()[:300]}")
    # ccusage may print a stray line before JSON; grab from first '{'.
    txt = out.stdout
    i = txt.find("{")
    if i < 0:
        raise RuntimeError(f"no JSON in ccusage output: {txt[:200]!r}")
    return json.loads(txt[i:])


def noncache_tokens(d):
    """input + output tokens from a ccusage record (block tokenCounts or weekly row)."""
    tc = d.get("tokenCounts", d)
    return int(tc.get("inputTokens", 0)) + int(tc.get("outputTokens", 0))


def accurate_reset_minutes(block_start_iso):
    """Minutes until the real session reset = (actual first message of the active
    window + 5h). ccusage floors the block start to the clock hour, so its countdown
    reads several minutes short of Claude Code's /usage. We recover the true
    first-message timestamp from the ~/.claude JSONL logs. Returns int minutes, or
    None on any failure (caller falls back to ccusage's projection)."""
    try:
        floored = datetime.fromisoformat(block_start_iso.replace("Z", "+00:00"))
    except Exception:
        return None
    cutoff = floored.timestamp() - 3600  # ignore files untouched before this window
    earliest = None
    pattern = os.path.join(os.path.expanduser("~/.claude/projects"), "*", "*.jsonl")
    for path in glob.glob(pattern):
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            with open(path, "r", errors="ignore") as fh:
                for line in fh:
                    p = line.find('"timestamp"')
                    if p < 0:
                        continue
                    a = line.find('"', p + 11)
                    z = line.find('"', a + 1)
                    if a < 0 or z < 0:
                        continue
                    try:
                        dt = datetime.fromisoformat(line[a + 1:z].replace("Z", "+00:00"))
                    except Exception:
                        continue
                    if dt >= floored:
                        if earliest is None or dt < earliest:
                            earliest = dt
                        break  # ascending log; first in-window entry is this file's min
        except OSError:
            continue
    if earliest is None:
        return None
    reset = earliest + timedelta(hours=5)
    rem = (reset - datetime.now(timezone.utc)).total_seconds() / 60.0
    return max(0, int(round(rem)))


def read_session():
    """Current active 5-hour block. Returns (tokens, reset_minutes, cost)."""
    data = run_ccusage(["blocks", "--active", "--json"])
    blocks = data.get("blocks", [])
    if not blocks:
        return 0, None, 0.0
    b = blocks[0]
    reset = accurate_reset_minutes(b.get("startTime", "")) if b.get("startTime") else None
    if reset is None:  # fall back to ccusage's hour-floored projection
        reset = (b.get("projection") or {}).get("remainingMinutes")
    return noncache_tokens(b), reset, float(b.get("costUSD", 0.0))


def read_week():
    """Current calendar week (Monday-start, matching ccusage). Returns (tokens, cost)."""
    data = run_ccusage(["weekly", "--json"])
    weeks = data.get("weekly", [])
    if not weeks:
        return 0, 0.0
    today = date.today()
    week_start = today - timedelta(days=today.weekday())  # Monday
    for w in weeks:
        try:
            p = datetime.strptime(w["period"], "%Y-%m-%d").date()
        except Exception:
            continue
        if p == week_start:
            return noncache_tokens(w), float(w.get("totalCost", 0.0))
    # No row for this week yet -> nothing used this week.
    return 0, 0.0


SESSION_KEY_FILE = os.path.expanduser("~/.claude-session-key")


def _org_id():
    """Organization UUID for the claude.ai usage endpoint (from ~/.claude.json)."""
    env = os.environ.get("CLAUDE_ORG_ID")
    if env:
        return env
    try:
        with open(os.path.expanduser("~/.claude.json")) as f:
            return (json.load(f).get("oauthAccount") or {}).get("organizationUuid")
    except Exception:
        return None


def _reset_minutes(iso, now):
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return max(0, int(round((dt - now).total_seconds() / 60.0)))
    except Exception:
        return None


def claude_web_usage():
    """EXACT usage from claude.ai's internal API — the same numbers Claude Code's
    /usage shows. Needs the sessionKey cookie in ~/.claude-session-key plus curl_cffi
    (Chrome-TLS impersonation, required to pass claude.ai's Cloudflare challenge).
    Returns a dict, or None on any failure so compute() can fall back to ccusage."""
    try:
        key = open(SESSION_KEY_FILE).read().strip()
    except Exception:
        return None
    if not key:
        return None
    org = _org_id()
    if not org:
        return None
    try:
        from curl_cffi import requests as creq
        r = creq.get(
            f"https://claude.ai/api/organizations/{org}/usage",
            cookies={"sessionKey": key},
            headers={"Accept": "application/json",
                     "Referer": "https://claude.ai", "Origin": "https://claude.ai"},
            impersonate="chrome", timeout=20)
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    fh, sd = d.get("five_hour") or {}, d.get("seven_day") or {}
    op = d.get("seven_day_opus") or {}
    s_pct, w_pct = fh.get("utilization"), sd.get("utilization")
    if s_pct is None and w_pct is None:
        return None
    now = datetime.now(timezone.utc)
    return {
        "ok": True,
        "session_pct": max(0, int(round(s_pct))) if s_pct is not None else 0,
        "weekly_pct": max(0, int(round(w_pct))) if w_pct is not None else 0,
        "weekly_opus_pct": int(round(op["utilization"])) if op.get("utilization") is not None else None,
        "session_reset_minutes": _reset_minutes(fh.get("resets_at"), now),
        "weekly_reset_minutes": _reset_minutes(sd.get("resets_at"), now),
        "source": "claude.ai",
        "ts": int(time.time()),
    }


def compute():
    web = claude_web_usage()           # exact numbers from claude.ai when available
    if web:
        return web
    # Fallback: ccusage token estimate (used only if the cookie is missing/expired)
    s_tokens, reset_min, s_cost = read_session()
    w_tokens, w_cost = read_week()
    s_pct = round(SESSION_OFFSET_PCT + 100.0 * s_tokens / SESSION_LIMIT_TOKENS) if (SESSION_LIMIT_TOKENS and s_tokens > 0) else 0
    w_pct = round(100.0 * w_tokens / WEEKLY_LIMIT_TOKENS) if WEEKLY_LIMIT_TOKENS else 0
    return {
        "ok": True,
        "session_pct": max(0, s_pct),
        "weekly_pct": max(0, w_pct),
        "session_tokens": s_tokens,
        "session_limit": SESSION_LIMIT_TOKENS,
        "session_reset_minutes": reset_min,
        "session_cost_usd": round(s_cost, 2),
        "weekly_tokens": w_tokens,
        "weekly_limit": WEEKLY_LIMIT_TOKENS,
        "weekly_cost_usd": round(w_cost, 2),
        "source": "ccusage-estimate",
        "ts": int(time.time()),
    }


# --- cache + background refresher --------------------------------------------
# The Arduino's HTTP timeout is short (~6s) and compute() can block for several
# seconds on the live claude.ai fetch. So we NEVER run compute() inside a request:
# a background thread keeps the cache warm and every GET is served instantly from
# the last known-good value (serve-stale). Otherwise a slow upstream fetch lands
# on an Arduino poll, the poll times out, and the meter shows "server no link".
_cache = {"at": 0.0, "val": None}
_lock = threading.Lock()


def _refresh_once():
    try:
        payload = compute()
    except Exception as e:
        payload = {"ok": False, "error": str(e)[:300], "ts": int(time.time())}
    with _lock:
        # Only overwrite the cache with successes; keep serving the last good
        # value through a transient upstream failure.
        if payload.get("ok") or _cache["val"] is None:
            _cache["at"] = time.time()
            _cache["val"] = payload
    return payload


def _refresher():
    while True:
        _refresh_once()
        time.sleep(CACHE_TTL)


def start_refresher():
    """Prime the cache synchronously, then refresh in the background forever."""
    _refresh_once()
    threading.Thread(target=_refresher, daemon=True).start()


def cached_payload():
    with _lock:
        if _cache["val"] is not None:
            return _cache["val"]
    # No background value yet (e.g. --once path or a request that raced startup):
    # fall back to a single inline compute so we still return something.
    return _refresh_once()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/usage", ""):
            payload = cached_payload()
            self._send(200 if payload.get("ok") else 503,
                       json.dumps(payload) + "\n")
        elif path == "/health":
            self._send(200, json.dumps({"ok": True, "ts": int(time.time())}) + "\n")
        else:
            self._send(404, json.dumps({"ok": False, "error": "not found"}) + "\n")

    def log_message(self, fmt, *args):  # quieter logs
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def serve():
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"claude_usage_server listening on http://0.0.0.0:{PORT}/usage")
    print(f"  SESSION_LIMIT_TOKENS={SESSION_LIMIT_TOKENS:,}  "
          f"WEEKLY_LIMIT_TOKENS={WEEKLY_LIMIT_TOKENS:,}  cache={CACHE_TTL}s")
    start_refresher()  # prime + keep cache warm so requests never block on the upstream fetch
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


def calibrate(session_pct_observed, weekly_pct_observed):
    """Given the % numbers /usage shows right now, print recommended limits."""
    s_tokens, _, _ = read_session()
    w_tokens, _ = read_week()
    print(f"current session non-cache tokens: {s_tokens:,}")
    print(f"current weekly  non-cache tokens: {w_tokens:,}")
    if session_pct_observed > 0:
        rec_s = round(s_tokens / (session_pct_observed / 100.0))
        print(f"\n# /usage session = {session_pct_observed}%  ->")
        print(f"SESSION_LIMIT_TOKENS = {rec_s:_}")
    else:
        print("\n(session % was 0 — run more before calibrating session)")
    if weekly_pct_observed > 0:
        rec_w = round(w_tokens / (weekly_pct_observed / 100.0))
        print(f"\n# /usage weekly = {weekly_pct_observed}%  ->")
        print(f"WEEKLY_LIMIT_TOKENS = {rec_w:_}")
    else:
        print("\n(weekly % was 0 — run more before calibrating weekly)")
    print("\nPaste those into the top of this file (or export them) and restart.")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--calibrate":
        s = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        w = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        calibrate(s, w)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--once":
        print(json.dumps(compute(), indent=2))
    else:
        serve()
