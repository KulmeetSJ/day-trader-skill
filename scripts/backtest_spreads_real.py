#!/usr/bin/env python3
"""Credit-spread backtest on REAL option prices -- NSE F&O bhavcopy (end-of-day closes), research only.

The main spread backtest (scripts/backtest_spreads.py) prices options with a MODEL (Black-Scholes on
INDIA VIX) and uses today's expiry weekday for every past week. This one checks its rules against what
the market actually paid:

    python3 scripts/backtest_spreads_real.py fetch      # NSE daily F&O bhavcopies -> bt_cache/bhav/ (resumable)
    python3 scripts/backtest_spreads_real.py report     # each rule on real closes, real expiry dates

How a trade is priced:
  * Expiries are the real ones listed in the bhavcopy (NIFTY weeklies were Thursdays until 2025, etc.).
    Monthly = the last listed expiry of its month. Entry = the session `days_before` sessions earlier.
  * Strikes: each OTM strike's implied vol is solved from its own real close, giving its delta; the
    short leg is the strike whose |delta| is closest to the rule's target, the hedge `width_steps`
    strikes further out. Both legs must have traded that day (contracts > 0) -- no stale closes.
  * Entry credit = real closes with the same slippage as the model run (max(0.5 pt, 3 %) per leg),
    held to expiry, settled at intrinsic on the real index close (bhavcopy underlying / index cache).
    Full option charges from trader-budget per leg, a worthless leg still charged at Rs 0.05.
  * Lots: today's lot sizes (NIFTY 65, BANKNIFTY 30) for every year, like the model run.
Closing prices are a settlement-style average, not a fill you were guaranteed: treat +/- a few rupees per
lot as noise. Paper research only; nothing here places an order.
"""

import argparse
import csv
import datetime
import io
import json
import os
import statistics
import sys
import time
import urllib.request
import zipfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("trader-alerts", "trader-budget", "scripts"):
    _p = os.path.join(BASE_DIR, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backtest_spreads as model  # noqa: E402  (same slippage, charges, lots, summary and pass rule)

CACHE = os.path.join(model.CACHE_DIR, "bhav")
SYMS = ("NIFTY", "BANKNIFTY")
FROM = "2019-02-11"                 # NIFTY weeklies start; same span as the model run
NEW_FORMAT_FROM = datetime.date(2024, 7, 8)
UA = "Mozilla/5.0 (research script)"
MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

# Rules to check: the three live ones and the candidate weekly bear call.
RULES = (
    ("NIFTY monthly Bear Call", "NIFTY", False, 5, "CE", 0.20, 2),
    ("BANKNIFTY monthly trend", "BANKNIFTY", False, 10, "trend", 0.20, 2),
    ("NIFTY weekly Bull Put", "NIFTY", True, 2, "PE", 0.20, 2),
    ("NIFTY weekly Bear Call (candidate)", "NIFTY", True, 2, "CE", 0.20, 2),
)


# ---------------------------------------------------------------- fetch

def urls(d):
    new = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_%s_F_0000.csv.zip" % d.strftime("%Y%m%d")
    old = ("https://nsearchives.nseindia.com/content/historical/DERIVATIVES/%d/%s/fo%02d%s%dbhav.csv.zip"
           % (d.year, MON[d.month - 1], d.day, MON[d.month - 1], d.year))
    return (new, old) if d >= NEW_FORMAT_FROM else (old, new)


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read()


def parse(raw):
    """{sym: {"spot": x|None, "opt": {expiry: {"CE"|"PE": {strike: close}}}}} -- traded contracts only."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    text = z.read(z.namelist()[0]).decode("utf-8", "replace")
    out = {s: {"spot": None, "opt": {}} for s in SYMS}
    for row in csv.DictReader(io.StringIO(text)):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if "TckrSymb" in row:                                   # UDiFF (2024-07-08 on)
            if row.get("FinInstrmTp") != "IDO":
                continue
            sym, exp, k, typ = row["TckrSymb"], row["XpryDt"], row["StrkPric"], row["OptnTp"]
            close, n, und = row["ClsPric"], row["TtlNbOfTxsExctd"] or row["TtlTradgVol"], row.get("UndrlygPric")
        else:                                                   # old format
            if row.get("INSTRUMENT") != "OPTIDX":
                continue
            sym, typ, k, close, n, und = (row["SYMBOL"], row["OPTION_TYP"], row["STRIKE_PR"], row["CLOSE"],
                                          row["CONTRACTS"], None)
            exp = datetime.datetime.strptime(row["EXPIRY_DT"], "%d-%b-%Y").date().isoformat()
        if sym not in out or typ not in ("CE", "PE"):
            continue
        try:
            close, n, k = float(close), float(n or 0), float(k)
        except ValueError:
            continue
        if n <= 0 or close <= 0:
            continue
        out[sym]["opt"].setdefault(exp, {"CE": {}, "PE": {}})[typ][str(k)] = close
        if und and out[sym]["spot"] is None:
            try:
                out[sym]["spot"] = float(und)
            except ValueError:
                pass
    return out


def cmd_fetch(a):
    import calendar_in
    os.makedirs(CACHE, exist_ok=True)
    d, end = datetime.date.fromisoformat(a.start), datetime.date.fromisoformat(a.end)
    got = miss = 0
    while d <= end:
        path = os.path.join(CACHE, d.isoformat() + ".json")
        ok, _, _ = calendar_in.is_trading_day_in(d, exchange="NSE")
        if ok and not os.path.exists(path):
            data = None
            for u in urls(d):
                try:
                    data = parse(get(u))
                    break
                except Exception:
                    time.sleep(a.pause)
            if data and any(v["opt"] for v in data.values()):
                with open(path, "w") as fh:
                    json.dump(data, fh, separators=(",", ":"))
                got += 1
            else:
                miss += 1
            time.sleep(a.pause)
            if (got + miss) % 50 == 0:
                print("%s fetched %d, missing %d" % (d, got, miss), flush=True)
        d += datetime.timedelta(days=1)
    print("done: fetched %d, missing %d -> %s" % (got, miss, CACHE))
    return 0


# ---------------------------------------------------------------- pricing on real closes

def implied_vol(price, spot, k, t, kind):
    """Bisection on Black-Scholes; None if the price is outside what any vol can produce."""
    intrinsic = max(0.0, (spot - k) if kind == "CE" else (k - spot))
    if t <= 0 or price <= intrinsic + 1e-6:
        return None
    lo, hi = 0.01, 3.0
    if model.bs(spot, k, t, hi, kind)["price"] < price:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if model.bs(spot, k, t, mid, kind)["price"] < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def pick_real(chain, spot, t, kind, delta_target, width_steps, step):
    """Short strike by real-price delta; hedge width_steps*step further OTM. Both must have traded."""
    best = None
    for ks, px in chain.items():
        k = float(ks)
        if (kind == "PE" and k >= spot) or (kind == "CE" and k <= spot):
            continue
        if abs(k / step - round(k / step)) > 1e-9:
            continue                                   # off the standard strike grid
        iv = implied_vol(px, spot, k, t, kind)
        if iv is None:
            continue
        d = abs(model.bs(spot, k, t, iv, kind)["delta"])
        if best is None or abs(d - delta_target) < abs(best[2] - delta_target):
            best = (k, px, d)
    if best is None:
        return None
    long_k = best[0] - width_steps * step if kind == "PE" else best[0] + width_steps * step
    lp = chain.get(str(long_k))
    if lp is None:
        return None
    return best[0], best[1], long_k, lp, best[2]


def load_days():
    days = {}
    for f in sorted(os.listdir(CACHE)):
        if f.endswith(".json"):
            with open(os.path.join(CACHE, f)) as fh:
                days[f[:-5]] = json.load(fh)
    return days


def index_closes():
    with open(model.INDEX_CACHE) as fh:
        data = json.load(fh)
    return {s: {b["date"]: b["c"] for b in data[s]} for s in SYMS}


def expiries(days, sym, weekly):
    seen = sorted({e for d in days.values() for e in d[sym]["opt"]})
    if weekly:
        return seen
    by_month = {}
    for e in seen:
        by_month[e[:7]] = max(by_month.get(e[:7], e), e)
    return sorted(by_month.values())


def run_rule(rule, days, idx):
    name, sym, weekly, before, side, delta, width = rule
    meta = model.INDEX[sym]
    dates = sorted(days)
    pos = {d: i for i, d in enumerate(dates)}
    closes = idx[sym]
    trades, skipped = [], {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    for exp in expiries(days, sym, weekly):
        if exp not in pos:
            skip("expiry day not in data")
            continue
        i0 = pos[exp] - before
        if i0 < 0:
            continue
        d0 = dates[i0]
        spot = closes.get(d0) or days[d0][sym]["spot"]
        settle = closes.get(exp) or days[exp][sym]["spot"]
        if not spot or not settle:
            skip("no index close")
            continue
        kind = side
        if side == "trend":
            hist = [closes[d] for d in sorted(closes) if d <= d0][-20:]
            if len(hist) < 20:
                skip("no 20-day history")
                continue
            kind = "PE" if spot > statistics.mean(hist) else "CE"
        chain = (days[d0][sym]["opt"].get(exp) or {}).get(kind) or {}
        t = max((datetime.date.fromisoformat(exp) - datetime.date.fromisoformat(d0)).days, 0) / 365.0
        pk = pick_real(chain, spot, t, kind, delta, width, meta["step"])
        if pk is None:
            skip("no traded strikes near the target")
            continue
        short_k, ps, long_k, pl, dlt = pk
        credit = (ps - model.slip(ps)) - (pl + model.slip(pl))
        if credit <= 0.5:
            skip("credit <= 0.5 after slippage")
            continue
        lot = meta["lot"]
        iv_s = max(0.0, (settle - short_k) if kind == "CE" else (short_k - settle))
        iv_l = max(0.0, (settle - long_k) if kind == "CE" else (long_k - settle))
        exit_cost = min(max(iv_s - iv_l, 0.0), abs(short_k - long_k))
        chg = (model.leg_charges(ps - model.slip(ps), max(iv_s, 0.05), lot, d0)
               + model.leg_charges(max(iv_l, 0.05), pl + model.slip(pl), lot, d0))
        net = (credit - exit_cost) * lot - chg
        trades.append({"sym": sym, "kind": kind, "date": d0, "expiry": exp, "outcome": "expiry",
                       "spot": spot, "settle": settle, "short_k": short_k, "long_k": long_k, "delta": round(dlt, 3),
                       "credit": round(credit, 2), "exit_cost": round(exit_cost, 2),
                       "max_loss": round((abs(short_k - long_k) - credit) * lot, 0), "net": round(net, 0)})
    return trades, skipped


def cmd_report(a):
    days, idx = load_days(), index_closes()
    if not days:
        print("no bhavcopies cached -- run fetch first")
        return 1
    ds = sorted(days)
    print("REAL option closes (NSE bhavcopy), %d sessions %s .. %s; design < %s <= holdout. Rs per lot, net of "
          "slippage + charges." % (len(ds), ds[0], ds[-1], model.HOLDOUT_FROM))
    out = []
    for rule in RULES:
        tr, sk = run_rule(rule, days, idx)
        des = model.summarize([t for t in tr if t["date"] < model.HOLDOUT_FROM])
        hol = model.summarize([t for t in tr if t["date"] >= model.HOLDOUT_FROM])
        al = model.summarize(tr)
        ok = model.passes(des, hol, al)
        out.append({"rule": rule[0], "design": des, "holdout": hol, "all": al, "passes": ok, "skipped": sk})
        print("\n== %s  -> %s" % (rule[0], "PASS" if ok else "FAIL"))
        for part, m in (("design", des), ("holdout", hol), ("all", al)):
            if not m.get("n"):
                print("  %-8s n=0" % part)
                continue
            print("  %-8s n=%3d win %5.1f%% avg %+6.0f  avg win %+5.0f  avg loss %+6.0f  worst %+6.0f  max dd %+7.0f  "
                  "years+ %s" % (part, m["n"], m["win%"], m["avg"], m["avg_win"], m["avg_loss"], m["worst"],
                                 m["max_dd"], "%.0f%%" % m["years_pos%"] if m["years_pos%"] is not None else "-"))
        if sk:
            print("  skipped: %s" % ", ".join("%s %d" % kv for kv in sorted(sk.items())))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(out, fh, indent=1)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--start", default=FROM)
    f.add_argument("--end", default=(datetime.date.today() - datetime.timedelta(days=1)).isoformat())
    f.add_argument("--pause", type=float, default=0.8)
    r = sub.add_parser("report")
    r.add_argument("--json", default=os.path.join(model.CACHE_DIR, "spreads_real_report.json"))
    a = ap.parse_args(argv)
    return {"fetch": cmd_fetch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
