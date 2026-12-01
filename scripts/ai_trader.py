#!/usr/bin/env python3
"""AI Trader -- wakes Claude (headless, with the day-trader MCP server) when there is something to decide.

Paper only. The AI decides; trader-mcp/book.py sizes, risk-checks (trader-risk must PASS), fills on paper
and exits on rules.

    python3 scripts/ai_trader.py run                  # stays up on trading days (see below)
    python3 scripts/ai_trader.py trigger --reason "…" # one AI decision now (for any external API/webhook)
    python3 scripts/ai_trader.py mark                 # apply automatic exits now (no AI)
    python3 scripts/ai_trader.py show                 # the AI paper account

`run` (council review 2026-12-01: live AI entries are PAUSED; the AI decides in SHADOW mode):
  * a mark thread applies the automatic exits every MARK_SECONDS in session -- stop / target / 15:20 flat-by /
    time stop / the momentum basket's stops -- deterministic, no AI, and never stalled by a long AI run;
  * wakes the AI when there is something to decide: the watcher's intraday alerts (batched until
    ALERT_BATCH_AT so the 09:30 rush is ONE decision, then at once), an open position needing management
    (NIFTY crosses its open, or a position reaches +/-0.5R), or a scheduled review (09:50, 11:00, 13:30, 15:50);
  * caps AI runs (MAX_RUNS_PER_DAY, MIN_GAP_MIN apart).

    nohup caffeinate -i python3 scripts/ai_trader.py run >> trader/state/ai_trader.log 2>&1 &
"""

import argparse
import csv
import datetime
import json
import os
import subprocess
import sys
import threading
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
REVIEWS = (datetime.time(9, 50), datetime.time(11, 0), datetime.time(13, 30), datetime.time(15, 50))
OPEN, CLOSE = datetime.time(9, 15), datetime.time(15, 30)
POLL_SECONDS = 120
MARK_SECONDS = 60
MAX_RUNS_PER_DAY = 10
MIN_GAP_MIN = 10
AI_TIMEOUT_S = 900
# 2026-12-01: the 09:30-09:35 alert rush made 3 entries in 10 minutes -- one bet on NIFTY. Alerts before this
# time are held and judged together in ONE run.
ALERT_BATCH_AT = datetime.time(9, 50)
MANAGE_R = 0.5          # wake to manage an open position once it reaches +/- this many R

PROMPT = """You are the decision-maker for a PAPER account (Indian markets, NSE), using the day-trader MCP tools
(nse-live / nse-history are optional read-only context).
Why you were woken: {reason}

YOUR RECORD SO FAR (read it first):
{stats}

STATUS (council review 2026-12-01, user approved): live AI entries are PAUSED. Evidence: NIFTY and 94% of
NIFTY200 drift DOWN from open to close on average (equity returns are earned overnight); the watcher's setups
beat random picks but gross ~Rs 55/trade vs ~Rs 73 charges; a book-faithful 1-year replay of the quick-profit
plan lost Rs 9.5k; no time-of-day / gap / NIFTY / 1-trade-a-day filter survived a holdout; option buys don't fit
a Rs 2,000 stop. The investing pool is run by a rules-based momentum basket, not by you.

YOUR JOB NOW: prove (or disprove) that your judgement adds value, using shadow_trade. A shadow trade fills at the
live price + 1 tick, is walked with the real exit rules and scored after charges. You are judged over >= 100
shadow trades on: average net R > 0 AND a Brier score of your p_win below the base rate's.

Rules:
1. The DEFAULT is NO TRADE. The average alert loses money after charges. Record a shadow trade only when you can
   name the specific evidence that makes THIS one better than the average alert -- and give p_win honestly
   (the base rate for watcher alerts is roughly 0.35-0.40 net-profitable; say what moves you off it).
2. No daily rupee target and no trade quota. Zero trades is a fine day. Never several longs on the same NIFTY
   move: they are one bet, not three.
3. Plan each shadow trade like a real one: stop where the setup is proven wrong, a realistic intraday target
   (trading pool, flat by 15:20) or a multi-day one (investing pool). No entries after 15:00.
4. Open real positions (if any): manage them with close_position only for a stated reason; stops, targets,
   15:20 flat-by and time stops run automatically. You can't widen or move a stop.
5. preview_equity_trade / preview_option_trades will refuse (TRADING_POOL_PAUSED / INVESTING_RULES_ONLY) --
   don't retry them.
6. Finish with 3-6 lines: what you recorded and why (with p_win), or why you passed.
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
        s = {"date": today, "alerts": 0, "reviews": [], "runs": 0, "last_run": None, "managed": [],
             "nifty_side": None}
    s.setdefault("managed", [])
    return s


def save_seen(s):
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh)
    os.replace(tmp, SEEN_PATH)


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


def pending_reasons(seen, now, bk=None):
    """What's new since the AI last looked. Updates `seen` in place. `bk` (the paper book) enables the
    management wake for open positions."""
    today = now.strftime("%Y-%m-%d")
    reasons = []
    alerts = read_rows("opportunities.csv", lambda r: r.get("date") == today)
    if len(alerts) > seen["alerts"] and now.time() >= ALERT_BATCH_AT:
        new = alerts[seen["alerts"]:]
        reasons.append("%d new intraday alert(s) from the market watcher -- leads only; the default is no trade "
                       "(judge them together; correlated longs are one bet): %s" % (len(new), "; ".join(
                           "%s %s entry %s stop %s target %s" % (r.get("symbol"), r.get("setup"), r.get("entry"),
                                                                 r.get("stop"), r.get("target")) for r in new)))
        seen["alerts"] = len(alerts)
    if bk is not None:
        reasons += manage_reasons(seen, now, bk)
    for t in REVIEWS:
        key = t.strftime("%H:%M")
        if now.time() >= t and key not in seen["reviews"] and (now - now.replace(hour=t.hour, minute=t.minute)).seconds < 1800:
            reasons.append("scheduled %s review" % key)
            seen["reviews"].append(key)
    return reasons


def manage_reasons(seen, now, bk):
    """Wake to MANAGE open positions: one reaches +/-MANAGE_R (once per position and side), or NIFTY's last
    completed 5m close crosses its open while a trading-pool position is open. Errors never wake the AI."""
    out = []
    try:
        book = book_mod.load(bk.path)
        opened = bk.open_positions(book)
    except Exception:
        return out
    flagged = seen.setdefault("managed", [])
    for p in opened:
        r = p.get("open_R")
        if r is None or p.get("source") == "rule":      # the basket is rule-managed, not the AI's
            continue
        side = "up" if r >= MANAGE_R else "down" if r <= -MANAGE_R else None
        key = "%s|%s" % (p["id"], side)
        if side and key not in flagged:
            flagged.append(key)
            out.append("open position %s %s is at %+.2fR -- manage it (hold, or close_position with a reason)"
                       % (p["pool"], p["symbol"], r))
    if any(p["pool"] == "trading" for p in opened):
        try:
            nt = bk.nifty_trend()
            side = "above" if nt["close"] > nt["open"] else "below"
            if seen.get("nifty_side") and side != seen["nifty_side"]:
                out.append("NIFTY crossed %s its open (%.2f vs %.2f at %s) with a trading-pool position open"
                           % (side, nt["close"], nt["open"], nt["at"]))
            seen["nifty_side"] = side
        except Exception:
            pass
    return out


def record_stats(bk):
    """Shadow + real record for the prompt (the AI sees its own results every run)."""
    try:
        return json.dumps({"shadow": bk.shadow_stats(), "real": bk.journal_stats()}, default=str)
    except Exception as e:
        return "unavailable (%s)" % str(e)[:120]


def run_ai(reason, dry=False, stats=None):
    """One headless Claude session with only the day-trader MCP tools. Returns its final text."""
    if stats is None:
        stats = record_stats(book_mod.Book())
    cmd = ["claude", "-p", PROMPT.format(reason=reason, stats=stats), "--mcp-config", MCP_CONFIG, "--strict-mcp-config",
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
    for p in res.get("shadow_closed") or []:
        emit("SHADOW EXIT %s %s %s at %.2f -> net Rs %+.0f (%sR, p_win %s)" % (
            p["pool"], p["symbol"], p["exit_reason"], p["exit"], p["net_inr"], p["R"], p.get("p_win")))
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


def mark_loop(bk, stop_event=None):
    """Automatic exits on their own thread: a 10-minute AI run must not stall a stop (council 2026-12-01).
    The book's file lock keeps this and the AI's MCP server from overwriting each other."""
    while not (stop_event is not None and stop_event.is_set()):
        now = now_ist()
        if is_trading_day(now.date()) and OPEN <= now.time() <= datetime.time(15, 35):
            mark(bk)
        time.sleep(MARK_SECONDS)


def cmd_run(a):
    bk = book_mod.Book()
    notifier = phone_alerts.Notifier(log=emit)
    emit("phone alerts: %s" % ("on" if notifier.enabled else "off (run scripts/phone_alerts.py setup)"))
    emit("AI TRADER start: paper only; SHADOW mode (live AI entries paused 2026-12-01); marks every %ds in its own "
         "thread; AI runs max %d/day, %d min apart. Ctrl-C to stop." % (MARK_SECONDS, MAX_RUNS_PER_DAY, MIN_GAP_MIN))
    threading.Thread(target=mark_loop, args=(bk,), name="mark", daemon=True).start()
    last_deferred = None
    while True:
        now = now_ist()
        if is_trading_day(now.date()) and OPEN <= now.time() <= datetime.time(16, 0):
            notify(notifier, bk)                 # leads + exits go out before the AI run, not after it
            seen = load_seen()
            reasons = pending_reasons(seen, now, bk)
            last = datetime.datetime.fromisoformat(seen["last_run"]) if seen.get("last_run") else None
            gap_ok = last is None or (now - last).total_seconds() >= MIN_GAP_MIN * 60
            gap_ok = gap_ok or any("intraday alert(s) from the market watcher" in r or r.startswith("open position")
                                   or r.startswith("NIFTY crossed") for r in reasons)   # these can't wait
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
