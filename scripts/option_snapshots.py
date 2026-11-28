#!/usr/bin/env python3
"""Option-chain recorder (research data, read-only, 2026-11-28).

Historical INTRADAY option prices aren't available to us (Upstox expired-instrument data needs the Plus
plan; NSE bhavcopy has daily closes only), so the quick-profit option buys can't be backtested. This
records our own history: every 5 minutes in the NSE session it saves a compact snapshot of the nearest
expiry chain for each underlying -- spot, and for the strikes within +/-STRIKES_EACH_SIDE of ATM:
bid/ask/ltp/volume/OI/IV/delta for CE and PE. A few weeks of it lets a replay price BUY_CE/BUY_PE with
real bid/ask.

    python3 scripts/option_snapshots.py run          # loop (started daily by daily_start.py)
    python3 scripts/option_snapshots.py once         # one snapshot now (any time; tier says if stale)

Output: trader/state/option_snaps/YYYY-MM-DD.jsonl, one JSON line per (time, underlying). ~1-2 MB/day.
Never places an order; Upstox is read-only.
"""

import argparse
import datetime
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("trader-alerts", "scripts"):
    _p = os.path.join(BASE_DIR, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
OUT_DIR = os.path.join(BASE_DIR, "trader", "state", "option_snaps")
UNDERLYINGS = ("NIFTY", "BANKNIFTY")
STRIKES_EACH_SIDE = 20
OPEN, CLOSE = datetime.time(9, 15), datetime.time(15, 30)
STEP_MIN = 5
LAG_S = 20            # snapshot 20 s after each 5-minute boundary (after the candle closes)
LEG_KEYS = ("bid", "ask", "last_price", "volume", "open_interest", "iv")


def now_ist():
    return datetime.datetime.now(IST)


def emit(line):
    sys.stdout.write("%s %s\n" % (now_ist().strftime("%Y-%m-%d %H:%M:%S"), line))
    sys.stdout.flush()


def compact(chain, at, each_side=STRIKES_EACH_SIDE):
    """The research fields of one chain dict, trimmed to +/-each_side strikes around ATM."""
    rows = sorted(chain.get("strikes") or [], key=lambda r: float(r["strike"]))
    atm = chain.get("atm_strike")
    if atm is None and rows and chain.get("underlying_price") is not None:
        spot = float(chain["underlying_price"])
        atm = min(rows, key=lambda r: abs(float(r["strike"]) - spot))["strike"]
    idx = next((i for i, r in enumerate(rows) if atm is not None and float(r["strike"]) == float(atm)), len(rows) // 2)
    keep = rows[max(0, idx - each_side): idx + each_side + 1]
    out = []
    for r in keep:
        row = {"k": float(r["strike"])}
        for side in ("ce", "pe"):
            leg = r.get(side) or {}
            if leg:
                d = {k: leg.get(k) for k in LEG_KEYS}
                d["delta"] = (leg.get("greeks") or {}).get("delta")
                row[side] = d
        out.append(row)
    return {"at": at, "underlying": chain.get("underlying"), "spot": chain.get("underlying_price"),
            "expiry": chain.get("expiry"), "atm": atm, "pcr": chain.get("pcr"),
            "data_status": chain.get("data_status"), "strikes": out}


def snapshot(provider, at=None, out_dir=OUT_DIR, underlyings=UNDERLYINGS):
    """Fetch and append one snapshot per underlying. Returns (written, errors)."""
    at = at or now_ist()
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, at.date().isoformat() + ".jsonl")
    written, errors = 0, []
    for sym in underlyings:
        try:
            ch = provider.get_option_chain(sym)
            rec = compact(ch.to_dict() if hasattr(ch, "to_dict") else ch, at.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:                      # one failure must not stop the other underlying
            errors.append("%s: %s" % (sym, str(e).strip().splitlines()[-1][:160] if str(e).strip() else type(e).__name__))
            continue
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        written += 1
    return written, errors


def next_slot(now):
    """The next 5-minute boundary + LAG_S, inside the session; None after the close."""
    base = now.replace(second=0, microsecond=0)
    m = (base.minute // STEP_MIN + 1) * STEP_MIN
    t = base.replace(minute=0) + datetime.timedelta(minutes=m, seconds=LAG_S)
    open_dt = now.replace(hour=OPEN.hour, minute=OPEN.minute, second=LAG_S, microsecond=0)
    if t < open_dt:
        t = open_dt
    close_dt = now.replace(hour=CLOSE.hour, minute=CLOSE.minute, second=LAG_S, microsecond=0)
    return t if t <= close_dt else None


def is_trading_day(d):
    import calendar_in
    return bool(calendar_in.is_trading_day_in(d)[0])


def cmd_run(a):
    import upstox_speed
    upstox_speed.apply("option_snaps")
    import data_in
    provider = data_in.get_provider()
    emit("OPTION SNAPS start: %s every %d min in session -> %s (read-only)"
         % (",".join(UNDERLYINGS), STEP_MIN, os.path.relpath(OUT_DIR, BASE_DIR)))
    count = 0
    while True:
        now = now_ist()
        try:
            trading = is_trading_day(now.date())
        except Exception as e:
            emit("calendar unreadable (%s); not recording" % e)
            trading = False
        nxt = next_slot(now) if trading else None
        if nxt is None:
            emit("OPTION SNAPS end of day: %d snapshots" % count)
            return 0
        time.sleep(max(0.0, (nxt - now_ist()).total_seconds()))
        w, errs = snapshot(provider)
        count += w
        if errs:
            emit("snapshot %s: %d written, errors: %s" % (nxt.strftime("%H:%M"), w, "; ".join(errs)))
        elif nxt.minute % 30 == 0:
            emit("alive: %d snapshots today" % count)


def cmd_once(a):
    import data_in
    w, errs = snapshot(data_in.get_provider())
    print("wrote %d snapshot(s)%s" % (w, (" | errors: " + "; ".join(errs)) if errs else ""))
    return 0 if w else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("once")
    a = ap.parse_args(argv)
    return {"run": cmd_run, "once": cmd_once}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
