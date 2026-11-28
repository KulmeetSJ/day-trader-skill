#!/usr/bin/env python3
"""AI Trader -- wakes Claude (headless, with the day-trader MCP server) when there is something to decide.

Paper only. The AI decides; trader-mcp/book.py sizes, risk-checks (trader-risk must PASS), fills on paper
and exits on rules.

    python3 scripts/ai_trader.py run                  # stays up on trading days (see below)
    python3 scripts/ai_trader.py trigger --reason "…" # one AI decision now (for any external API/webhook)
    python3 scripts/ai_trader.py mark                 # apply automatic exits now (no AI)
    python3 scripts/ai_trader.py show                 # the AI paper account

`run`, every 2 minutes during the NSE session (and once after the close):
  * marks the book: stop / target / 15:20 flat-by / time stop -- deterministic, no AI;
  * wakes the AI when there is something NEW: an intraday alert from market_watch (at once, even inside the
    run gap; the AI judges each one -- alerts are leads, not orders), setups refused just under the net
    R:R gate (hourly at most, never into runs kept for the reviews ahead), an option spread call (options_watch), a new multi-day scan (equity_calls), or a
    scheduled review (09:35, 11:00, 13:30, and 15:50 for the investing pool);
  * caps AI runs (MAX_RUNS_PER_DAY, MIN_GAP_MIN apart) so a busy tape can't run up the bill.

    nohup caffeinate -i python3 scripts/ai_trader.py run >> trader/state/ai_trader.log 2>&1 &
"""

import argparse
import csv
import datetime
import json
import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE_DIR, "trader-mcp"))
sys.path.insert(0, os.path.join(BASE_DIR, "trader-alerts"))
import book as book_mod  # noqa: E402
sys.path.insert(0, os.path.join(BASE_DIR, "scripts"))
import phone_alerts  # noqa: E402  (scripts/phone_alerts.py: iMessage alerts to the user's iPhone)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
STATE = os.path.join(BASE_DIR, "trader", "state")
MCP_CONFIG = os.path.join(BASE_DIR, ".mcp.json")
SEEN_PATH = os.path.join(STATE, "ai_trader_seen.json")
REVIEWS = (datetime.time(9, 35), datetime.time(11, 0), datetime.time(13, 30), datetime.time(15, 50))
OPEN, CLOSE = datetime.time(9, 15), datetime.time(15, 30)
POLL_SECONDS = 120
MAX_RUNS_PER_DAY = 16
MIN_GAP_MIN = 10
AI_TIMEOUT_S = 900
# Refused setups (2026-11-20 change): waking on every 25 refusals burned 10 of 16 runs on setups the AI
# always passed (net R:R 1.2-1.9 after charges) and starved the 15:50 review. Now only NEAR-GATE refusals
# (long, net R:R >= NEAR_GATE_RR) wake it, at most once per REFUSED_EVERY_MIN, and never into the runs kept
# for the scheduled reviews still ahead.
NEAR_GATE_RR = 1.8
REFUSED_EVERY_MIN = 60

PROMPT = """You are the trader for a PAPER account (Indian markets, NSE). Use the day-trader MCP tools to trade;
the nse-live / nse-history tools (official NSE data, read-only) are optional context.
Why you were woken: {reason}

STYLE (user decision 2026-11-28): the TRADING pool runs QUICK-PROFIT intraday trading -- book small, steady
gains (Rs 1,500-5,000 a day on the Rs 1L pool) instead of waiting for far 2R+ targets. The trading pool's
gate is net reward:risk >= 1.0 after charges (portfolio shows min_net_reward_risk per pool), so a close,
realistic target for the time left is fine. Trading-pool stock longs are only allowed while NIFTY is up
(above its open and 5m EMA20) -- preview refuses them otherwise with NIFTY_FILTER; on a falling NIFTY look
at BUY_PE on the index instead, or wait. The investing pool keeps the 2.0 gate and has no NIFTY filter.

Do this:
1. portfolio -> see both pools (trading: intraday; investing: multi-day), free capital, risk used today, limits.
2. market_status. If the market is closed, only review the investing pool / plan for tomorrow; no intraday trades.
   For the tape in one call: nse-live cm_get_live_indices / nse_get_market_movers (breadth, VIX, sector leaders).
3. OPEN TRADING-POOL POSITIONS: book profit with close_position when the move stalls, momentum fades or
   the day's realistic range is used up -- a +0.6-1R win in hand beats a round trip to the stop. Never
   widen or move a stop (you can't); exits at stop / target / 15:20 still run automatically.
4. NEW INTRADAY ALERTS from the market watcher (listed above, if any) are LEADS, not orders: the watcher's
   2.2R targets are often too far for one session. For a lead you like, re-plan it: stop at real structure,
   target at the nearest realistic level (day high, prior resistance, VWAP band) -- 1.0-1.5R net is fine.
   Prefer trades WITH NIFTY and the sector, price still near the trigger (not chased), volume confirming.
   (Taking every alert blindly lost Rs 9,689 over 2026-11-20..26 -- pick, don't spray.)
5. get_signals (and get_quote / get_bars / get_news on anything you consider). Also check index options:
   preview_option_trades on NIFTY / BANKNIFTY when the index has a clear intraday direction -- a BUY_CE or
   BUY_PE that PASSes is a valid quick-profit trade.
6. For the best idea(s): preview_equity_trade / preview_option_trades. If PASS, place_trade with a specific
   rationale. A BLOCK is final -- don't fiddle the stop just to squeeze past the gate; a stop must sit where
   the setup is proven wrong.
7. Aim for 1-3 good quick trades a day in the trading pool when the tape allows; skip a day only when nothing
   reasonable is on offer, and say why. Per-trade, daily-loss and trades/day limits still apply.
8. Finish with 3-6 lines: what you did and why, or why you passed.
"""


def now_ist():
    return datetime.datetime.now(IST)


def emit(line):
    sys.stdout.write("%s %s\n" % (now_ist().strftime("%Y-%m-%d %H:%M:%S"), line))
    sys.stdout.flush()


def load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as fh:
            s = json.load(fh)
    except (OSError, ValueError):
        s = {}
    today = now_ist().strftime("%Y-%m-%d")
    if s.get("date") != today:
        s = {"date": today, "alerts": 0, "refused": 0, "refused_at": None, "spread_calls": 0,
             "scan_date": s.get("scan_date"), "reviews": [], "runs": 0, "last_run": None}
    s.setdefault("refused_at", None)
    return s


def save_seen(s):
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh)
    os.replace(tmp, SEEN_PATH)


def count_rows(name, where):
    path = os.path.join(STATE, name)
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8", newline="") as fh:
        return sum(1 for r in csv.DictReader(fh) if where(r))


def latest_scan_date():
    path = os.path.join(STATE, "equity_calls.csv")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", newline="") as fh:
        return max((r.get("scan_date") or "" for r in csv.DictReader(fh)), default=None)


def read_rows(name, where):
    path = os.path.join(STATE, name)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return [r for r in csv.DictReader(fh) if where(r)]


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def reviews_left(seen, now):
    """Scheduled reviews still ahead today (each keeps one AI run in reserve)."""
    return sum(1 for t in REVIEWS if t.strftime("%H:%M") not in seen["reviews"] and now.time() < t)


def pending_reasons(seen, now):
    """What's new since the AI last looked. Updates `seen` in place."""
    today = now.strftime("%Y-%m-%d")
    reasons = []
    alerts = read_rows("opportunities.csv", lambda r: r.get("date") == today)
    if len(alerts) > seen["alerts"]:
        new = alerts[seen["alerts"]:]
        reasons.append("%d new intraday alert(s) from the market watcher -- judge each; take only the ones "
                       "you can justify: %s" % (len(new), "; ".join(
                           "%s %s entry %s stop %s target %s" % (r.get("symbol"), r.get("setup"), r.get("entry"),
                                                                 r.get("stop"), r.get("target")) for r in new)))
        seen["alerts"] = len(alerts)
    near = read_rows("rejected.csv", lambda r: r.get("date") == today and r.get("kind") == "equity"
                     and (_num(r.get("net_rr")) or 0) >= NEAR_GATE_RR)
    last = seen.get("refused_at")
    due = last is None or (now - datetime.datetime.fromisoformat(last)).total_seconds() >= REFUSED_EVERY_MIN * 60
    spare = MAX_RUNS_PER_DAY - seen["runs"] - reviews_left(seen, now) > 0
    if len(near) > seen["refused"] and due and spare:
        new = near[seen["refused"]:]
        reasons.append("%d new setup(s) refused just under the net R:R gate (>= %.1f): %s -- your call whether "
                       "any deserves a trade with a stop at real structure" % (
                           len(new), NEAR_GATE_RR, ", ".join(sorted(set(r.get("symbol") or "?" for r in new)))))
        seen["refused"] = len(near)
        seen["refused_at"] = now.isoformat()
    n = count_rows("options_calls.csv", lambda r: str(r.get("time", "")).startswith(today) and r.get("status") == "CALL")
    if n > seen["spread_calls"]:
        reasons.append("new option credit-spread call")
        seen["spread_calls"] = n
    sd = latest_scan_date()
    if sd and sd != seen.get("scan_date"):
        reasons.append("new multi-day equity scan for %s (investing pool)" % sd)
        seen["scan_date"] = sd
    for t in REVIEWS:
        key = t.strftime("%H:%M")
        if now.time() >= t and key not in seen["reviews"] and (now - now.replace(hour=t.hour, minute=t.minute)).seconds < 1800:
            reasons.append("scheduled %s review" % key)
            seen["reviews"].append(key)
    return reasons


def run_ai(reason, dry=False):
    """One headless Claude session with only the day-trader MCP tools. Returns its final text."""
    cmd = ["claude", "-p", PROMPT.format(reason=reason), "--mcp-config", MCP_CONFIG, "--strict-mcp-config",
           "--allowedTools", "mcp__day-trader", "mcp__nse-live", "mcp__nse-history",
           "--disallowedTools", "mcp__nse-history__force_gc", "--output-format", "text"]
    if dry:
        return "DRY RUN: " + " ".join(cmd[:2]) + " ..."
    out = subprocess.run(cmd, cwd=BASE_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         universal_newlines=True, timeout=AI_TIMEOUT_S)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "claude exit %d" % out.returncode).strip()[-400:])
    return out.stdout.strip()


def is_trading_day(d):
    try:
        import calendar_in
        return bool(calendar_in.is_trading_day_in(d)[0])
    except Exception:
        return d.weekday() < 5


def mark(bk):
    try:
        res = bk.mark()
    except Exception as e:
        emit("MARK ERROR %s" % e)
        return
    for p in res["closed"]:
        emit("EXIT %s %s %s at %.2f -> net Rs %+.0f (%sR)" % (p["pool"], p["symbol"], p["exit_reason"], p["exit"],
                                                            p["net_inr"], p["R"]))
    for m in res["open"]:
        if m.get("error"):
            emit("MARK %s: %s" % (m["symbol"], m["error"]))


def notify(notifier, bk):
    """Phone alerts (scripts/phone_alerts.py): never let a messaging problem stop trading."""
    try:
        sent = notifier.check(bk, now_ist())
        if sent:
            emit("PHONE alert sent: %s" % sent.splitlines()[2][:120] if len(sent.splitlines()) > 2 else "PHONE alert sent")
    except Exception as e:
        emit("PHONE ERROR %s" % str(e)[:200])


def cmd_run(a):
    bk = book_mod.Book()
    notifier = phone_alerts.Notifier(log=emit)
    emit("phone alerts: %s" % ("iMessage on" if notifier.enabled else "off (run scripts/phone_alerts.py setup)"))
    emit("AI TRADER start: paper only; marks every %ds in session; AI runs max %d/day, %d min apart. Ctrl-C to stop."
         % (POLL_SECONDS, MAX_RUNS_PER_DAY, MIN_GAP_MIN))
    last_deferred = None
    while True:
        now = now_ist()
        if is_trading_day(now.date()) and OPEN <= now.time() <= datetime.time(16, 0):
            if now.time() <= datetime.time(15, 35):
                mark(bk)
            notify(notifier, bk)                 # leads + exits go out before the AI run, not after it
            seen = load_seen()
            reasons = pending_reasons(seen, now)
            last = datetime.datetime.fromisoformat(seen["last_run"]) if seen.get("last_run") else None
            gap_ok = last is None or (now - last).total_seconds() >= MIN_GAP_MIN * 60
            gap_ok = gap_ok or any("intraday alert(s) from the market watcher" in r for r in reasons)  # alerts can't wait
            if reasons and seen["runs"] < MAX_RUNS_PER_DAY and gap_ok:
                seen["runs"] += 1
                seen["last_run"] = now.isoformat()
                save_seen(seen)
                why = "; ".join(reasons)
                emit("AI RUN %d: %s" % (seen["runs"], why))
                try:
                    emit("AI SAYS:\n" + run_ai(why, dry=a.dry_run))
                except Exception as e:
                    emit("AI ERROR %s" % str(e)[-300:])
                notify(notifier, bk)             # the AI's own trades, right away
            elif reasons and reasons != last_deferred:
                last_deferred = reasons
                emit("AI deferred (%s): %s" % ("daily run cap" if seen["runs"] >= MAX_RUNS_PER_DAY else "too soon",
                                               "; ".join(reasons)))
                # not saved: the reasons stay pending and wake the AI once the gap/cap allows
            else:
                save_seen(seen)
        time.sleep(POLL_SECONDS)


def cmd_trigger(a):
    emit("AI TRIGGER: %s" % a.reason)
    print(run_ai(a.reason, dry=a.dry_run))
    return 0


def cmd_mark(a):
    mark(book_mod.Book())
    return 0


def cmd_show(a):
    print(json.dumps(book_mod.Book().summary(), indent=1, default=str))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="log what would wake the AI, don't call it")
    t = sub.add_parser("trigger")
    t.add_argument("--reason", required=True)
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("mark")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    os.chdir(BASE_DIR)
    return {"run": cmd_run, "trigger": cmd_trigger, "mark": cmd_mark, "show": cmd_show}.get(a.cmd, lambda _: ap.print_help())(a)


if __name__ == "__main__":
    sys.exit(main() or 0)
