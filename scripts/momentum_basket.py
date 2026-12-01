#!/usr/bin/env python3
"""Momentum basket -- the INVESTING pool's rules-based strategy (council review 2026-12-01, user approved P2).

PAPER ONLY. Rules, not AI picks. Every entry goes through the AI paper book (trader-mcp/book.py) with
source="rule": trader-budget sizing, trader-risk PASS, the Rs 2,000 per-trade / Rs 5,000 daily-risk / 3
entries-a-day limits and the investing pool's Rs 1,00,000 hard cap all apply unchanged.

The rule (researcher's 10y test, council/researcher/mom_stop.py; design 2018-21 / holdout 2022-26):
  * universe  -- the NIFTY200 list (trader/universe_nifty200.txt), top UNIVERSE_N by 60-day median traded
                 value among names with >= MIN_HISTORY daily bars;
  * signal    -- 12-1 momentum: close 21 sessions ago / close 252 sessions ago - 1;
  * portfolio -- TOP_N names, ~Rs SLOT_INR each; on the first session of each month keep a holding while it
                 ranks inside BUFFER_N, sell the rest (REBALANCE), buy the best-ranked names not held;
  * exits     -- hard stop STOP_PCT below entry (checked on 5m bars by the book's mark, like a GTT), a
                 +TARGET_PCT target (so the 2.0 net R:R gate passes), the monthly rebalance, and a
                 MAX_HOLD_DAYS time stop. A stopped name stays in cash until the next rebalance.
  * pacing    -- entries are queued and placed at RUN_AT on trading days until the day's 3 entries /
                 Rs 5,000 risk are used; the rest wait for the next session (a full build takes ~4 sessions).

What to expect (backtest, NOT a promise): ~12%/yr with ~-30% drawdowns -- 1-4 points/yr better than a random
10-stock basket from the same universe, inside the noise. The universe is TODAY's NIFTY200 list, so history
flatters it (survivorship). Judge it against the benchmarks tracked here: NIFTYBEES buy-and-hold and a
seeded random 10-stock basket, rolled at each rebalance.

    python3 scripts/momentum_basket.py rank            # today's ranking (no trades)
    python3 scripts/momentum_basket.py run             # daemon: once a day at RUN_AT on trading days
    python3 scripts/momentum_basket.py once [--force]  # one pass now
    python3 scripts/momentum_basket.py show            # basket vs benchmarks
"""

import argparse
import datetime
import json
import os
import random
import statistics
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("trader-mcp", "trader-alerts", "scripts"):
    _p = os.path.join(BASE_DIR, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
STATE_PATH = os.path.join(BASE_DIR, "trader", "state", "momentum_basket.json")
UNIVERSE_FILE = os.path.join(BASE_DIR, "trader", "universe_nifty200.txt")
POOL = "investing"
SETUP = "mom12_1"
UNIVERSE_N = 100
TOP_N = 10
BUFFER_N = 20
LOOKBACK = 252
SKIP = 21
MIN_HISTORY = 260
STOP_PCT = 0.15
TARGET_PCT = 0.35
SLOT_INR = 10000.0
MAX_HOLD_DAYS = 260
RUN_AT = datetime.time(9, 30)
RUN_UNTIL = datetime.time(14, 45)
BENCH_SYMBOL = "NIFTYBEES"
BENCH_FALLBACK = "NIFTY"
RANDOM_SEED = 20261201


def now_ist():
    return datetime.datetime.now(IST)


def emit(line):
    sys.stdout.write("%s %s\n" % (now_ist().strftime("%Y-%m-%d %H:%M:%S"), line))
    sys.stdout.flush()


# ---------------------------------------------------------------- pure rules (unit-tested)

def universe(daily, n=UNIVERSE_N, min_history=MIN_HISTORY):
    """Top `n` symbols by 60-day median traded value (close x volume), among names with >= min_history bars."""
    rows = []
    for s, bars in daily.items():
        if len(bars) < min_history:
            continue
        tv = statistics.median(float(b["c"]) * float(b.get("v") or 0) for b in bars[-60:])
        rows.append((tv, s))
    rows.sort(reverse=True)
    return [s for _, s in rows[:n]]


def momentum(bars, lookback=LOOKBACK, skip=SKIP):
    """12-1 momentum: close `skip` sessions ago over the close `lookback` sessions ago, minus 1."""
    if len(bars) < lookback:
        return None
    h = bars[-lookback:]
    first, last = float(h[0]["c"]), float(h[-1 - skip]["c"])
    return last / first - 1.0 if first > 0 else None


def rank(daily, n=UNIVERSE_N):
    """[(symbol, momentum)] best first, over the liquidity universe."""
    out = [(s, momentum(daily[s])) for s in universe(daily, n)]
    return sorted([x for x in out if x[1] is not None], key=lambda x: -x[1])


def plan_rebalance(ranked, held, top=TOP_N, buffer=BUFFER_N):
    """(sell, buy): keep a holding while it ranks inside `buffer`; fill up to `top` with the best not held."""
    order = [s for s, _ in ranked]
    keep = [s for s in held if s in order[:buffer]]
    buy = [s for s in order[:top] if s not in keep][:max(0, top - len(keep))]
    sell = [s for s in held if s not in keep]
    return sell, buy


def roll(bench, closes, new_holdings):
    """Chain a benchmark's value over the period since its last refs, then set new refs. Pure."""
    b = dict(bench or {"value": 1.0, "refs": {}})
    refs = b.get("refs") or {}
    rets = [closes[s] / refs[s] for s in refs if refs.get(s) and closes.get(s)]
    if rets:
        b["value"] = round(b["value"] * (sum(rets) / len(rets)), 6)
    b["refs"] = {s: closes[s] for s in new_holdings if closes.get(s)}
    return b


# ---------------------------------------------------------------- state

def load_state(path=STATE_PATH):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(s, path=STATE_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=1, default=str)
    os.replace(tmp, path)


def read_universe(path=UNIVERSE_FILE):
    with open(path, encoding="utf-8") as fh:
        return [ln.split("|")[0].strip().upper() for ln in fh if ln.strip() and not ln.startswith("#")]


def fetch_daily(syms):
    import equity_calls                     # completed daily bars (drops today's forming bar), paced Upstox
    return equity_calls.fetch_daily(syms, range_str="2y", workers=3)


# ---------------------------------------------------------------- the basket

class Basket(object):
    def __init__(self, book=None, state_path=STATE_PATH, fetch=None, universe_syms=None, clock=None, log=emit):
        if book is None:
            import book as book_mod
            book = book_mod.Book()
        self.bk = book
        self.state_path = state_path
        self.fetch = fetch or fetch_daily
        self.universe_syms = universe_syms
        self.clock = clock or now_ist
        self.log = log

    def held(self):
        import book as book_mod
        b = book_mod.load(self.bk.path)
        return [p for p in self.bk.open_positions(b, POOL) if p.get("source") == "rule" and p.get("setup") == SETUP]

    def rebalance(self, st, today):
        syms = self.universe_syms or read_universe()
        daily = self.fetch(sorted(set(syms + [BENCH_SYMBOL, BENCH_FALLBACK])))
        stocks = {s: b for s, b in daily.items() if s in syms}
        ranked = rank(stocks)
        if len(ranked) < BUFFER_N:
            raise RuntimeError("only %d names ranked (data problem?) -- not rebalancing" % len(ranked))
        held = self.held()
        sell, buy = plan_rebalance(ranked, [p["symbol"] for p in held])
        pos_rank = {s: i + 1 for i, (s, _) in enumerate(ranked)}
        for p in held:
            if p["symbol"] in sell:
                try:
                    self.bk.close(p["id"], "REBALANCE: %s ranks %s (> %d) on 12-1 momentum"
                                  % (p["symbol"], pos_rank.get(p["symbol"], "unranked"), BUFFER_N))
                    self.log("BASKET SELL %s (rebalance)" % p["symbol"])
                except Exception as e:
                    self.log("BASKET SELL %s failed: %s (retry next pass)" % (p["symbol"], e))
                    st.setdefault("pending_sells", []).append(p["id"])
        closes = {s: float(b[-1]["c"]) for s, b in daily.items() if b}
        bsym = BENCH_SYMBOL if closes.get(BENCH_SYMBOL) else BENCH_FALLBACK
        st["bench_nifty"] = roll(st.get("bench_nifty"), closes, [bsym])
        st["bench_nifty"]["symbol"] = bsym
        univ = [s for s, _ in ranked]
        rng = random.Random("%s|%s" % (RANDOM_SEED, today[:7]))
        st["bench_random"] = roll(st.get("bench_random"), closes, rng.sample(univ, min(TOP_N, len(univ))))
        st.update(month=today[:7], ranked_at=today, queue=buy,
                  ranking=[[s, round(m, 4)] for s, m in ranked[:BUFFER_N]])
        st.setdefault("started", today)
        st.setdefault("history", []).append({"date": today, "sell": sell, "buy": buy,
                                             "top": [s for s, _ in ranked[:TOP_N]]})
        self.log("BASKET REBALANCE %s: sell %s | buy %s | top10 %s" % (
            today, ",".join(sell) or "-", ",".join(buy) or "-", ",".join(s for s, _ in ranked[:TOP_N])))

    def buy_queue(self, st):
        held = set(p["symbol"] for p in self.held())
        queue = [s for s in st.get("queue") or [] if s not in held]
        rank_of = {s: i + 1 for i, (s, _) in enumerate(st.get("ranking") or [])}
        left = list(queue)
        for sym in queue:
            try:
                px = self.bk.quote(sym)[0]
                pv = self.bk.preview_equity(POOL, sym, stop=px * (1 - STOP_PCT), target=px * (1 + TARGET_PCT),
                                            setup=SETUP, source="rule", max_capital=SLOT_INR,
                                            max_hold_days=MAX_HOLD_DAYS)
            except Exception as e:
                msg = str(e)
                if "daily" in msg or "trades" in msg:
                    self.log("BASKET queue paused for today: %s" % msg[:160])
                    break
                self.log("BASKET skip %s: %s" % (sym, msg[:200]))
                left.remove(sym)
                continue
            if pv["verdict"] != "PASS":
                why = "; ".join(pv["reasons"])
                if any(k in why for k in ("daily", "trades", "window")):
                    self.log("BASKET queue paused for today: %s" % why[:160])
                    break
                self.log("BASKET skip %s: BLOCK %s" % (sym, why[:200]))
                left.remove(sym)
                continue
            try:
                self.bk.place(pv["preview_id"], "Momentum basket (rules, not AI): %s ranks %s of %d on 12-1 momentum "
                              "at the %s rebalance; stop -%d%%, target +%d%%, monthly review."
                              % (sym, rank_of.get(sym, "?"), UNIVERSE_N, st.get("month"), STOP_PCT * 100,
                                 TARGET_PCT * 100))
                self.log("BASKET BUY %s qty %s @ ~%.2f (capital Rs %.0f)" % (sym, pv["qty"], pv["entry"], pv["capital_inr"]))
                left.remove(sym)
            except Exception as e:
                self.log("BASKET place %s failed: %s (stays queued)" % (sym, str(e)[:200]))
                break
        st["queue"] = left

    def run_once(self, force=False):
        now = self.clock()
        today = now.date().isoformat()
        st = load_state(self.state_path)
        if not force:
            if st.get("last_run") == today or not (RUN_AT <= now.time() <= RUN_UNTIL):
                return False
        for pid in list(st.get("pending_sells") or []):
            try:
                self.bk.close(pid, "REBALANCE (retry)")
                st["pending_sells"].remove(pid)
            except Exception as e:
                if "no open position" in str(e):
                    st["pending_sells"].remove(pid)
        if st.get("month") != today[:7]:
            self.rebalance(st, today)
        self.buy_queue(st)
        st["last_run"] = today
        save_state(st, self.state_path)
        return True

    def report(self):
        st = load_state(self.state_path)
        if not st:
            return "Momentum basket: not started yet (first rebalance at %s on the next trading day)." % RUN_AT.strftime("%H:%M")
        import book as book_mod
        b = book_mod.load(self.bk.path)
        mine = [p for p in b["positions"] if p.get("source") == "rule" and p.get("setup") == SETUP]
        realized = sum(p["net_inr"] for p in mine if p["status"] == "CLOSED")
        unreal = sum((float(p.get("last") or p["entry"]) - p["entry"]) * p["qty"] for p in mine if p["status"] == "OPEN")
        cap = self.bk.cap(POOL)
        lines = ["Momentum basket (paper, rules) since %s -- month %s, ranked %s" % (st.get("started"), st.get("month"),
                                                                                   st.get("ranked_at")),
                 "Open %d | queued %s | realized Rs %+.0f | open P&L Rs %+.0f (before exit charges) | on Rs %.0f: %+.2f%%"
                 % (sum(1 for p in mine if p["status"] == "OPEN"), ",".join(st.get("queue") or []) or "-", realized, unreal,
                    cap, 100 * (realized + unreal) / cap)]
        for p in mine:
            if p["status"] == "OPEN":
                lines.append("  %-12s qty %4d entry %9.2f stop %9.2f target %9.2f last %s" % (
                    p["symbol"], p["qty"], p["entry"], p["stop"], p["target"], p.get("last", "-")))
        for k, name in (("bench_nifty", "NIFTY (%s) buy-and-hold" % (st.get("bench_nifty") or {}).get("symbol")),
                        ("bench_random", "random 10 of the same universe")):
            v = (st.get(k) or {}).get("value")
            if v is not None:
                lines.append("Benchmark %s: %+.2f%% through the last rebalance" % (name, 100 * (v - 1)))
        lines.append("Benchmarks roll at each rebalance; judge the basket over 12+ months, not days.")
        return "\n".join(lines)


def is_trading_day(d):
    try:
        import calendar_in
        return bool(calendar_in.is_trading_day_in(d)[0])
    except Exception:
        return d.weekday() < 5


def cmd_run(a):
    import upstox_speed
    upstox_speed.apply("equity_calls")
    bk = Basket()
    emit("MOMENTUM BASKET start: paper, rules-based investing pool; top %d by 12-1 momentum, buffer %d, monthly; "
         "stop -%d%%, target +%d%%, ~Rs %.0f/name; daily pass at %s IST." % (TOP_N, BUFFER_N, STOP_PCT * 100,
                                                                         TARGET_PCT * 100, SLOT_INR, RUN_AT.strftime("%H:%M")))
    while True:
        now = now_ist()
        if is_trading_day(now.date()):
            try:
                bk.run_once()
            except Exception as e:
                emit("BASKET ERROR %s" % str(e)[:300])
        time.sleep(60)


def cmd_once(a):
    import upstox_speed
    upstox_speed.apply("equity_calls")
    Basket().run_once(force=a.force)
    print(Basket().report())


def cmd_rank(a):
    import upstox_speed
    upstox_speed.apply("equity_calls")
    syms = read_universe()
    r = rank({s: b for s, b in fetch_daily(syms).items() if s in syms})
    for i, (s, m) in enumerate(r[:BUFFER_N]):
        print("%2d %-12s %+7.1f%%" % (i + 1, s, 100 * m))


def cmd_show(a):
    print(Basket().report())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    o = sub.add_parser("once")
    o.add_argument("--force", action="store_true", help="run now even outside the daily window")
    sub.add_parser("rank")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    os.chdir(BASE_DIR)
    return {"run": cmd_run, "once": cmd_once, "rank": cmd_rank, "show": cmd_show}.get(a.cmd, lambda _: ap.print_help())(a)


if __name__ == "__main__":
    sys.exit(main() or 0)
