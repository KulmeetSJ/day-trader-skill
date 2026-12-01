#!/usr/bin/env python3
"""Phone alerts: ntfy push and/or iMessage (2026-11-28; AI trades + strong leads).

Channels (any configured ones are used; a message counts as sent if one channel delivers it):
  * ntfy   -- a real iPhone push (ntfy app, free, no account) via ntfy.sh on a long random topic. AI trades
              go out at high priority (sound, lock screen, time-sensitive through Focus); leads at default.
  * imessage -- the Mac's Messages app texts the user's number. NOTE: iOS shows NO notification for a
              message sent to your own number (it arrives as one you sent), so this is a log, not an alert.
scripts/ai_trader.py calls Notifier.check() every poll (2 min) and right after each AI run:
  * AI TRADES  -- every OPEN / CLOSE in the AI book's journal (symbol, entry/stop/target or exit, net Rs);
  * STRONG LEADS -- new market-watcher equity alerts (already past the 2.0 net R:R gate) while NIFTY is up
    (the same NIFTY-up rule the trading pool enforces; no alert when NIFTY data is missing -- fail closed);
  * one end-of-day summary after 15:35.
Several items found in one check go out as ONE message. Paper only: these are notes, never orders.

    python3 scripts/phone_alerts.py setup --ntfy                 # creates a random ntfy topic, prints it
    python3 scripts/phone_alerts.py setup --to "+9198XXXXXXXX"   # (optional) iMessage copy
    python3 scripts/phone_alerts.py test                         # sends a test on every channel

Config (git-ignored): trader/state/notify.json {"ntfy_topic", "ntfy_server", "imessage_to", "enabled"}.
Nothing configured = alerts off. The topic is the only secret: anyone who knows it can read the alerts.
"""

import argparse
import csv
import secrets
import urllib.request
import datetime
import json
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(BASE_DIR, "trader", "state")
CONFIG_PATH = os.path.join(STATE, "notify.json")
SEEN_PATH = os.path.join(STATE, "notify_seen.json")
SUMMARY_AT = datetime.time(15, 35)
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# The text and the handle are passed as argv, never spliced into the script (no AppleScript injection).
_OSA = '''on run argv
    set theText to item 1 of argv
    set theHandle to item 2 of argv
    tell application "Messages"
        set svc to 1st account whose service type = iMessage
        send theText to participant theHandle of svc
    end tell
end run'''


def load_config(path=CONFIG_PATH):
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return None
    if not cfg.get("enabled", True):
        return None
    if not str(cfg.get("imessage_to") or "").strip() and not str(cfg.get("ntfy_topic") or "").strip():
        return None
    return cfg


def send_ntfy(server, topic, text, priority="default", title="Day Trader (paper)", opener=urllib.request.urlopen):
    """POST one push to ntfy. priority: min/low/default/high/urgent."""
    req = urllib.request.Request("%s/%s" % (server.rstrip("/"), topic), data=text.encode("utf-8"), method="POST",
                                 headers={"Title": title, "Priority": priority, "Tags": "chart_with_upwards_trend"})
    with opener(req, timeout=20) as resp:
        if getattr(resp, "status", 200) >= 300:
            raise RuntimeError("ntfy HTTP %s" % resp.status)


def send_all(cfg, text, priority="default"):
    """Send on every configured channel; raise only if none delivered."""
    errors, ok = [], 0
    if cfg.get("ntfy_topic"):
        try:
            send_ntfy(cfg.get("ntfy_server") or "https://ntfy.sh", cfg["ntfy_topic"], text, priority)
            ok += 1
        except Exception as e:
            errors.append("ntfy: %s" % str(e)[:150])
    if cfg.get("imessage_to"):
        try:
            send_imessage(cfg["imessage_to"], text)
            ok += 1
        except Exception as e:
            errors.append("imessage: %s" % str(e)[:150])
    if not ok:
        raise RuntimeError("; ".join(errors) or "no channel configured")
    return errors


def send_imessage(to, text, runner=subprocess.run):
    """Send one iMessage via the Messages app. Raises RuntimeError with osascript's message on failure."""
    out = runner(["osascript", "-e", _OSA, text, to], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 universal_newlines=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or "osascript exit %d" % out.returncode).strip()[-300:])


def _rs(x):
    try:
        return "Rs %+.0f" % float(x)
    except (TypeError, ValueError):
        return "Rs ?"


# Watcher leads are NOT pushed since 2026-12-01: the council review found the watcher's alerts lose after
# charges on average, so calling them "strong leads" on the phone was misleading. Set True to restore.
SEND_LEADS = False


def fmt_event(e):
    who = "BASKET" if e.get("source") == "rule" else "AI"
    if e.get("event") == "OPEN":
        why = str(e.get("rationale") or "").strip()
        return ("%s BUY %s (%s) x%s @ %s | stop %s | target %s\n%s"
                % (who, e.get("symbol"), e.get("pool"), e.get("qty"), e.get("entry"), e.get("stop"), e.get("target"),
                   (why[:220] + ("..." if len(why) > 220 else ""))))
    if e.get("event") == "CLOSE":
        return ("%s EXIT %s (%s) %s @ %s -> %s (%sR)"
                % (who, e.get("symbol"), e.get("pool"), e.get("reason"), e.get("exit"), _rs(e.get("net_inr")), e.get("R")))
    if e.get("event") == "SHADOW_OPEN":
        return ("AI SHADOW (not filled) %s (%s) @ %s | stop %s | target %s | p_win %s"
                % (e.get("symbol"), e.get("pool"), e.get("entry"), e.get("stop"), e.get("target"), e.get("p_win")))
    if e.get("event") == "SHADOW_CLOSE":
        return ("AI SHADOW EXIT %s (%s) %s @ %s -> %s (%sR) [not filled]"
                % (e.get("symbol"), e.get("pool"), e.get("reason"), e.get("exit"), _rs(e.get("net_inr")), e.get("R")))
    return None


def fmt_lead(r):
    return ("LEAD %s %s: entry %s stop %s target %s, qty %s, risk Rs %s, net R:R %s"
            % (r.get("symbol"), r.get("setup"), r.get("entry"), r.get("stop"), r.get("target"), r.get("qty"),
               r.get("risk_inr_incl_costs"), r.get("net_rr")))


class Notifier(object):
    def __init__(self, cfg=None, sender=None, seen_path=SEEN_PATH, state_dir=STATE, log=None):
        self.cfg = cfg if cfg is not None else load_config()
        self.sender = sender or send_all
        self.seen_path = seen_path
        self.state_dir = state_dir
        self.log = log or (lambda m: None)

    @property
    def enabled(self):
        return bool(self.cfg)

    def _load(self, today):
        try:
            with open(self.seen_path, encoding="utf-8") as fh:
                s = json.load(fh)
        except (OSError, ValueError):
            s = {}
        if s.get("date") != today:
            s = {"date": today, "journal_n": s.get("journal_n"), "leads_n": 0, "summary_sent": False}
        return s

    def _save(self, s):
        tmp = self.seen_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(s, fh)
        os.replace(tmp, self.seen_path)

    def _leads_today(self, today):
        path = os.path.join(self.state_dir, "opportunities.csv")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8", newline="") as fh:
            return [r for r in csv.DictReader(fh) if r.get("date") == today and r.get("kind") == "equity"]

    def check(self, bk, now):
        """Send whatever is new. Returns the message sent (or None). Never raises: a failed send is logged
        and retried next check (state isn't advanced)."""
        if not self.enabled:
            return None
        today = now.date().isoformat()
        s = self._load(today)
        journal = bk.journal_tail(100000)
        if s.get("journal_n") is None:          # first run ever: don't replay old history
            s["journal_n"] = len(journal)
            self._save(s)
        items = [t for t in (fmt_event(e) for e in journal[s["journal_n"]:]) if t]
        leads = self._leads_today(today)
        new_leads = leads[s["leads_n"]:]
        if new_leads and SEND_LEADS:
            try:
                nt = bk.nifty_trend()
                if nt["up"]:
                    items += [fmt_lead(r) for r in new_leads]
                else:
                    self.log("phone: %d lead(s) not sent, NIFTY not up (%.2f vs open %.2f, EMA20 %.2f)"
                             % (len(new_leads), nt["close"], nt["open"], nt["ema20"]))
            except Exception as e:              # fail closed: no NIFTY confirmation, no lead alert
                self.log("phone: %d lead(s) not sent, NIFTY check failed: %s" % (len(new_leads), str(e)[:120]))
        summary = None
        if now.time() >= SUMMARY_AT and not s["summary_sent"]:
            summary = self.summary(bk)
            items.append(summary)
        if not items:
            return None
        text = "Day Trader (paper) %s\n\n%s" % (now.strftime("%H:%M"), "\n\n".join(items))
        try:
            prio = "high" if any(i.startswith(("AI BUY", "AI EXIT", "BASKET BUY", "BASKET EXIT")) for i in items) else "default"
            errs = self.sender(self.cfg, text, prio)
            if errs:
                self.log("phone: partial delivery: %s" % "; ".join(errs))
        except Exception as e:
            self.log("phone: send failed (%s); will retry" % str(e)[:200])
            return None
        s["journal_n"] = len(journal)
        s["leads_n"] = len(leads)
        if summary:
            s["summary_sent"] = True
        self._save(s)
        return text

    def summary(self, bk):
        out = bk.summary()
        lines = ["END OF DAY"]
        for pool, p in out["pools"].items():
            lines.append("%s: today %s, %d entries, %d open, total realised %s"
                         % (pool, _rs(p["today_net_inr"]), p["entries_today"], len(p["open"]),
                            _rs(p["realized_net_inr"])))
        return "\n".join(lines)


def cmd_setup(a):
    os.makedirs(STATE, exist_ok=True)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        cfg = {}
    cfg["enabled"] = True
    if a.to:
        cfg["imessage_to"] = a.to.strip()
    if a.no_imessage:
        cfg.pop("imessage_to", None)
    if a.ntfy and not cfg.get("ntfy_topic"):
        cfg["ntfy_topic"] = "daytrader-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y")
        cfg["ntfy_server"] = "https://ntfy.sh"
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=1)
    print("wrote %s" % os.path.relpath(CONFIG_PATH, BASE_DIR))
    if cfg.get("ntfy_topic"):
        print("ntfy topic: %s" % cfg["ntfy_topic"])
    return 0


def cmd_test(a):
    cfg = load_config()
    if not cfg:
        print("no config: run  python3 scripts/phone_alerts.py setup --to <your number or Apple ID>")
        return 1
    errs = send_all(cfg, "Test alert from your Mac at %s IST. Phone alerts are on."
                    % datetime.datetime.now(IST).strftime("%H:%M"), priority="high")
    print("sent" + ((" (partial: %s)" % "; ".join(errs)) if errs else ""))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("--to", default=None, help="iMessage: your iPhone number (+91...) or Apple ID email")
    s.add_argument("--ntfy", action="store_true", help="create a random ntfy topic for push notifications")
    s.add_argument("--no-imessage", action="store_true", help="remove the iMessage channel")
    sub.add_parser("test")
    a = ap.parse_args(argv)
    return {"setup": cmd_setup, "test": cmd_test}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
