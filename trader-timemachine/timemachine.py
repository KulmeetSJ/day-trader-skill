#!/usr/bin/env python3
"""Time Machine for trader-timemachine. Standard library only.

Replays a planned day trade before you put capital at risk: 10,000 simulated
runs of the rest of the session from your entry, plus the same rule on every
past session in the data.

    python3 timemachine.py run                          # trader/plan.json, 10,000 replays, seed 19
    python3 timemachine.py run --write                  # also save trader/timemachine.json
    python3 timemachine.py run --until 15:55            # stop each replay at your flat-by time
    python3 timemachine.py run --seed 7 --replays 20000 --json
    python3 timemachine.py run --symbol TSLA --date 2026-10-19 --entry 364.18 \\
        --stop 358.32 --target 370.04 --entry-time "10:15 AM"
    python3 timemachine.py chart                        # ASCII fan chart of the replays
    python3 timemachine.py chart --from trader/timemachine.json

How the replays work (the reel's sim.py, same algorithm, same random draws):
  1. Fetch 60 days of 5-minute bars (range=60d interval=5m). Keep only FULL
     sessions before the plan's date (78 bars 9:30-16:00 ET for US; 75 bars
     9:15-15:30 IST for India). Half days, gaps and today are left out.
  2. The pool: for every bar slot 1..N-1 of the day, each past session's bar as
     ratios to the previous bar's close: (open, high, low, close) / prev close.
  3. One replay starts at the entry price and walks the rest of the session.
     For each bar i it picks a slot j = i + randint(-window, window), kept in
     1..N-1, then one past bar from pool[j] (random.choice), and scales it to
     the current price. The stop is checked before the target in every bar,
     so a bar that touches both counts as the stop (the conservative call).
  4. Outcomes: "target" or "stop" (whichever was touched first), or "neither"
     when the trade is still open at --until (default market close: 16:00 ET
     or 13:00 on an NYSE early-close day; 15:30 IST for NSE/BSE).
     "green" = target first, or above the entry at --until (below for a sell).
     R = the target's R at the target, -1 at the stop, otherwise
     (price at --until - entry) / risk. A gap through the stop still counts
     -1R here; a real fill can be worse.
  5. The price at --until: median and the 5th to 95th percentile of all
     replays (pct(a, q) = sorted a at index int(q * n)). The fan chart uses a
     second run of 2,000 paths with the same seed. The histogram has 24 bins
     between the 1st and 99th percentile.
  6. History: the plan's own rule (an opening-range breakout with the same
     opening range, stop rule and target R) re-run on every one of those past
     full sessions, first close beyond the range = entry, same stop-first rule.

The verdict line looks at the replays that hit one side (target or stop) and
compares the target's share of them, target / (target + stop), with the share
that breaks even at the plan's target R: 1 / (1 + R), so 50 % at 1R and 33 % at
2R. The gap, in percentage points:
  less than 5 points    "Close to a coin flip" (1R) / "Close to break-even" (other R)
  5 to 15 points        "Leans toward the target" / "Leans toward the stop"
  15 points or more     "Strongly toward the target" / "Strongly toward the stop"
Below it: a note when more than 40 % of the replays hit neither (the price at
--until decides those), and the average R when its sign goes against the lean.

5-minute bars only: Yahoo keeps 60 days of 5-min bars but only about 7 days of
1-min bars, too few sessions for a fair pool. The run refuses with a plain
message when there are fewer than 20 full sessions or the entry bar is not in
the data. Same plan, same data and same --seed give the same numbers on any
machine. A simulation built from the stock's own recent bars is not a
prediction: earnings, news and halts can do what the last 60 days never did.

Data: https://query2.finance.yahoo.com/v8/finance/chart/<T>?range=60d&interval=5m
(unofficial and free, can lag; falls back to query1 on 429 or 5xx).
--offline FILE reads a saved chart JSON (.json or .json.gz) instead.
Times are New York (ET) wall-clock; --now "2026-10-19 10:15" pins the clock.
"""

import argparse
import datetime
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_DIR = os.path.dirname(os.path.abspath(__file__))
_ALERT_DIR = os.path.join(os.path.dirname(_DIR), "trader-alerts")
if _ALERT_DIR not in sys.path:
    sys.path.insert(0, _ALERT_DIR)

# Cross-skill helpers live in ../trader-alerts (added to sys.path above)
try:
    import symbols_in  # type: ignore
    import calendar_in  # type: ignore
    import data_in  # type: ignore
except ImportError:
    symbols_in = None
    calendar_in = None
    data_in = None

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/KulmeetSJ/day-trader-skill)"
PAUSE = 0.5          # seconds between requests: be polite to free endpoints
BACKOFF = 5.0        # seconds to wait once after a 429
HOSTS = ("query2", "query1")
INTERVAL = 300       # 5-minute bars, in seconds
SESSION_BARS = 78    # 9:30 to 16:00 in 5-minute bars
OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60
SESSION_BARS_IN = 75 # 9:15 to 15:30 in 5-minute bars
OPEN_MIN_IN = 9 * 60 + 15
CLOSE_MIN_IN = 15 * 60 + 30
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
MIN_SESSIONS = 20
SAMPLE_PATHS = 160
BAND_PATHS = 2000
BAND_Q = (0.05, 0.25, 0.5, 0.75, 0.95)
HIST_BINS = 24
COIN_FLIP = 0.05     # verdict thresholds, see the docstring
STRONG = 0.15
MANY_NEITHER = 0.40
EPOCH = datetime.datetime(1970, 1, 1)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
NYSE_EARLY_CLOSE = {  # 1:00 p.m. ET, from https://www.nyse.com/markets/hours-calendars (read 2026-10-13)
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
EARLY_MIN = 13 * 60


class TMError(Exception):
    pass


def get_market_profile(a=None, plan=None):
    if a and getattr(a, "market", None):
        return a.market.upper()
    env = os.environ.get("BHARAT_MARKET")
    if env and env.upper() in ("IN", "INDIA"):
        return "IN"
    if plan and isinstance(plan, dict) and plan.get("market"):
        return str(plan["market"]).upper()
    sym = (plan or {}).get("symbol", "") if isinstance(plan, dict) else ""
    if not sym and a and getattr(a, "symbol", None):
        sym = a.symbol
    if sym:
        s = sym.upper()
        if s.endswith((".NS", ".BO", "-EQ")):
            return "IN"
        if "-" in s or "&" in s:
            return "IN"
    return "US"


# ---------------------------------------------------------------- time

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))   # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))    # 2:00 EDT
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def to_local(utc, market="US"):
    if market == "IN":
        return utc.replace(tzinfo=None) + IST_OFFSET
    return to_eastern(utc)


def local_to_utc(local, market="US"):
    if market == "IN":
        return local.replace(tzinfo=None) - IST_OFFSET
    return eastern_to_utc(local)


def _market_iso(utc, market="US"):
    if utc is None:
        return None
    if market == "IN":
        return to_local(utc, market="IN").strftime("%Y-%m-%dT%H:%M:%S+05:30")
    dt = to_eastern(utc)
    hours = int(round((utc - dt).total_seconds() / 3600))
    return "%s-%02d:00" % (dt.strftime("%Y-%m-%dT%H:%M:%S"), hours)


def parse_now(text, market="US"):
    """ISO time -> naive UTC. A time without an offset is taken as market local time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    raw = text.strip()
    upper = raw.upper()
    if upper.endswith(" IST"):
        t = raw[:-4].strip() + "+05:30"
    elif upper.endswith(" ET"):
        t = raw[:-3].strip()
        try:
            dt = datetime.datetime.fromisoformat(t)
            if dt.tzinfo is None:
                return eastern_to_utc(dt)
            return (dt - dt.utcoffset()).replace(tzinfo=None)
        except ValueError:
            raise TMError('--now wants a time like "2026-10-19 10:15" (New York) or ...Z (UTC)')
    else:
        t = raw.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        lbl = "IST" if market == "IN" else "New York"
        raise TMError("--now wants a time like \"2026-10-19 10:15\" (%s) or ...Z (UTC)" % lbl)
    if dt.tzinfo is None:
        return local_to_utc(dt, market=market)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def _parse_utc(text, market="US"):
    if not text:
        return None
    try:
        return parse_now(str(text), market=market)
    except TMError:
        return None


def _bar_end_utc(bar, market="US"):
    d = datetime.date.fromisoformat(bar["date"])
    hh, mm = [int(x) for x in bar["start"].split(":")]
    end_local = datetime.datetime(d.year, d.month, d.day, hh, mm) + datetime.timedelta(minutes=5)
    return local_to_utc(end_local, market=market)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_clock(text, what, market="US"):
    """'10:15 AM', '10:15am', '15:55' or '3:55' (a bare 1 to 8 o'clock means p.m.) -> minutes after midnight."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(?:([AaPp])\.?\s*[Mm]\.?)?\s*$", str(text or ""))
    if not m:
        lbl = "an IST" if market == "IN" else "a New York"
        raise TMError("%s wants %s time like 10:15 AM or 15:55, not %r" % (what, lbl, text))
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if mi > 59 or h > 23 or (ap and not 1 <= h <= 12):
        raise TMError("%s %r is not a clock time" % (what, text))
    if ap == "p" and h != 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 8:
        h += 12
    return h * 60 + mi


def clock12(minutes):
    h, m = divmod(minutes, 60)
    return "%d:%02d %s" % (h % 12 or 12, m, "AM" if h < 12 else "PM")


def clock24(minutes):
    return "%02d:%02d" % divmod(minutes, 60)


# ---------------------------------------------------------------- data

def chart_url(sym, host="query2"):
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(sym.upper().replace(".", "-")))


def _sleep(seconds):
    time.sleep(seconds)


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_chart(sym):
    """One request for 60 days of 5-min bars. query2 first, one retry after a 429,
    then query1 on 429 or 5xx."""
    last = None
    for n, host in enumerate(HOSTS):
        if n:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = chart_url(sym, host)
            try:
                return _get(url)
            except urllib.error.HTTPError as e:
                last = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if e.code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if e.code == 429 or e.code >= 500:
                    break
                if e.code == 404:
                    raise TMError("Yahoo has no chart for %s (HTTP 404): check the ticker" % sym.upper())
                raise TMError("Yahoo answered HTTP %d for %s" % (e.code, sym.upper()))
            except urllib.error.URLError as e:
                raise TMError("could not reach Yahoo: %s" % e.reason)
            except OSError as e:
                raise TMError("could not reach Yahoo: %s" % e)
    if last == 429:
        raise TMError("Yahoo is rate limiting (HTTP 429). Wait a minute and run it again.")
    raise TMError("Yahoo answered HTTP %s for %s on both hosts. Try again later." % (last, sym.upper()))


def read_offline(path, sym):
    """A saved Yahoo chart file (.json or .json.gz), or a folder holding <SYM>-60d5m.json(.gz)."""
    if os.path.isdir(path):
        for name in (
            "%s-60d5m.json" % sym.upper(), "%s-60d5m.json.gz" % sym.upper(),
            "%s-5m.json" % sym.upper(), "%s-5m.json.gz" % sym.upper(),
            "%s.json" % sym.upper(), "%s.json.gz" % sym.upper(),
        ):
            if os.path.exists(os.path.join(path, name)):
                path = os.path.join(path, name)
                break
        else:
            raise TMError("no %s-60d5m.json(.gz) in %s" % (sym.upper(), path))
    if not os.path.exists(path):
        raise TMError("no offline chart file %s" % path)
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    except OSError as e:
        raise TMError("could not read %s: %s" % (path, e))


def chart_result(text, sym):
    try:
        data = json.loads(text)
    except ValueError:
        raise TMError("Yahoo returned something that is not JSON for %s" % sym.upper())
    chart = data.get("chart") if isinstance(data, dict) else None
    if not isinstance(chart, dict):
        raise TMError("Yahoo returned something unexpected for %s" % sym.upper())
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise TMError("Yahoo has no data for %s: %s" % (sym.upper(), err.get("description") or "unknown ticker"))
    return res[0]


def parse_bars(result, now_utc, market="US"):
    """Yahoo chart result -> (meta, bars, dropped). Regular-session 5-min bars only,
    oldest first. Dropped: bars with a missing price, bars off the 5-minute grid
    (the live tick, e.g. 10:49:45), bars not complete yet (now < start + 5 min,
    where now is the earlier of --now and the data's own regularMarketTime), and
    bars outside session hours."""
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    as_of = now_utc
    rmt = meta.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and utc_of(rmt) < as_of:
        as_of = utc_of(rmt)
    dropped = {"no_price": 0, "off_grid": 0, "not_complete": 0, "outside_hours": 0}
    bars = {}
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    sess_bars = SESSION_BARS_IN if market == "IN" else SESSION_BARS
    for i, ts in enumerate(stamps):
        o, h, l, c, v = [col[i] if i < len(col) else None for col in cols]
        if ts is None or None in (o, h, l, c):
            dropped["no_price"] += 1
            continue
        ts = int(ts)
        if ts % INTERVAL:
            dropped["off_grid"] += 1
            continue
        start = utc_of(ts)
        local = to_local(start, market=market)
        mins = local.hour * 60 + local.minute - open_min
        if mins < 0 or mins >= sess_bars * 5:
            dropped["outside_hours"] += 1
            continue
        if start + datetime.timedelta(seconds=INTERVAL) > as_of:
            dropped["not_complete"] += 1
            continue
        bars[ts] = {"date": local.date().isoformat(), "slot": mins // 5, "start": local.strftime("%H:%M"),
                    "o": o, "h": h, "l": l, "c": c, "v": v or 0}
    return meta, [bars[t] for t in sorted(bars)], dropped


def split_sessions(bars):
    """{date: {slot: bar}}."""
    days = {}
    for b in bars:
        days.setdefault(b["date"], {})[b["slot"]] = b
    return days


def full_sessions(days, before, market="US"):
    """Full sessions strictly before the plan's date, oldest first,
    and the short ones that were left out (half days, gaps)."""
    sess_bars = SESSION_BARS_IN if market == "IN" else SESSION_BARS
    full, short = [], []
    for d in sorted(days):
        if d >= before:
            continue
        s = days[d]
        if len(s) == sess_bars or (market == "IN" and len(s) == 72):
            full.append((d, [s[i] for i in range(len(s))]))
        else:
            short.append({"date": d, "bars": len(s)})
    return full, short


# ---------------------------------------------------------------- the simulation (sim.py)

def build_pool(sessions, sess_bars=SESSION_BARS):
    """pool[i] = every past session's bar i as (o, h, l, c) / bar i-1's close, in date order."""
    pool = [[] for _ in range(sess_bars)]
    for _, D in sessions:
        limit = min(sess_bars, len(D))
        for i in range(1, limit):
            pc = D[i - 1]["c"]
            pool[i].append((D[i]["o"] / pc, D[i]["h"] / pc, D[i]["l"] / pc, D[i]["c"] / pc))
    return pool


def pct(a, q):
    return a[min(len(a) - 1, int(q * len(a)))]


def simulate(pool, entry, stop, target, k, last, replays=10000, seed=19, window=2, side="buy"):
    """Monte Carlo replays of bars k+1..last. Same draws and order as the reel's sim.py."""
    sess_bars = len(pool)
    long = side == "buy"
    risk = (entry - stop) if long else (stop - entry)
    r_target = round(((target - entry) if long else (entry - target)) / risk, 4)

    def slot(rng, i):
        return i if window == 0 else min(sess_bars - 1, max(1, i + rng.randint(-window, window)))

    rng = random.Random(seed)
    choice = rng.choice
    outcomes, closes, paths = [], [], []
    for n in range(replays):
        p = entry
        outcome = None
        keep = n < SAMPLE_PATHS
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            hi, lo, cl = p * h, p * l, p * c
            if outcome is None:
                if long:
                    if lo <= stop:
                        outcome = "stop"        # both inside one bar: count the loss (conservative)
                    elif hi >= target:
                        outcome = "target"
                else:
                    if hi >= stop:
                        outcome = "stop"
                    elif lo <= target:
                        outcome = "target"
            p = cl
            if keep:
                path.append(round(p, 2))
        outcomes.append(outcome or "close")
        closes.append(p)
        if keep:
            paths.append(path)
    cnt = {x: outcomes.count(x) for x in ("target", "stop", "close")}
    green = sum(1 for o, p in zip(outcomes, closes)
                if o == "target" or (o == "close" and (p > entry if long else p < entry)))
    Rs = [r_target if o == "target" else -1.0 if o == "stop" else ((p - entry) if long else (entry - p)) / risk
          for o, p in zip(outcomes, closes)]
    srt = sorted(closes)
    # percentile bands per bar for the fan chart: a second run of 2,000 paths, same seed
    rng = random.Random(seed)
    choice = rng.choice
    allp = []
    for n in range(BAND_PATHS):
        p = entry
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            p = p * c
            path.append(p)
        allp.append(path)
    bands = []
    for j in range(last - k + 1):
        col = sorted(pp[j] for pp in allp)
        bands.append([round(pct(col, q), 2) for q in BAND_Q])
    lo_, hi_ = pct(srt, 0.01), pct(srt, 0.99)
    W = (hi_ - lo_) / HIST_BINS
    bins = [0] * HIST_BINS
    for c in srt:
        b = int((c - lo_) / W) if W > 0 else 0
        if 0 <= b < HIST_BINS:
            bins[b] += 1
    return {
        "replays": replays, "seed": seed, "window": window, "bars_left": last - k,
        "p_target": round(cnt["target"] / replays, 4), "p_stop": round(cnt["stop"] / replays, 4),
        "p_neither": round(cnt["close"] / replays, 4), "p_green": round(green / replays, 4),
        "median_close": round(pct(srt, 0.5), 2), "p5_close": round(pct(srt, 0.05), 2),
        "p95_close": round(pct(srt, 0.95), 2), "avg_R": round(statistics.mean(Rs), 3),
        "r_at_target": r_target, "band_paths": BAND_PATHS, "bands": bands, "sample_paths": paths,
        "hist": {"lo": round(lo_, 2), "hi": round(hi_, 2), "bins": bins},
    }


# ---------------------------------------------------------------- stop rules and the history replay

def cents_away(x, long):
    """Round a stop to 0.01 sub-units (cent or paise), away from the entry: down for a buy, up for a sell."""
    c = round(x * 100, 4)
    return (math.floor(c) if long else math.ceil(c)) / 100.0


round_stop_away = cents_away


def opening_range(D, n):
    """(high, low) of the first n bars of a session given as {slot: bar} or a list."""
    rows = [D[i] for i in range(n)]
    return max(b["h"] for b in rows), min(b["l"] for b in rows)


def rule_stop(rule, oh, ol, entry, long):
    r = rule["stop_rule"]
    if r == "or_mid":
        return cents_away((oh + ol) / 2, long)
    if r in ("or_low", "or_high"):
        return cents_away(ol if long else oh, long)
    frac = rule["stop_pct"] / 100.0
    return cents_away(entry * (1 - frac) if long else entry * (1 + frac), long)


def simulate_exit(D, start, last, entry, stop, target, side="buy", breakeven_r=None, fills="ideal", tick=0.05):
    """Walk bars D[start..last] (a list or {slot: bar}) for one trade.

    Each bar checks the stop before the target, so a bar that touches both counts
    as the stop (the conservative call, same as the Monte Carlo). With
    breakeven_r, once a bar's high reaches entry + breakeven_r x risk the stop moves
    to the entry from the NEXT bar on (no intrabar look-ahead). Returns
    (outcome, exit_price, exit_slot), outcome one of "target", "stop",
    "breakeven" or "close" (still open at the `last` bar's close).

    fills="ideal" (default) exits exactly at the stop/target. fills="live" matches the AI paper book
    (trader-mcp/book.py): a stop exits at min(stop, bar open) - 1 tick (gap-through), a target at
    target - 1 tick, and a "close" at the close - 1 tick (longs; mirrored for shorts). The caller adds the
    entry's +1 tick. Research only -- the default is unchanged."""
    long = side == "buy"
    live = fills == "live"
    if fills not in ("ideal", "live"):
        raise ValueError("fills must be 'ideal' or 'live'")
    slip = -tick if long else tick
    risk = (entry - stop) if long else (stop - entry)
    cur = stop
    moved = False
    for i in range(start, last + 1):
        b = D[i] if not isinstance(D, dict) else D.get(i)
        if b is None:
            continue
        if (b["l"] <= cur) if long else (b["h"] >= cur):
            px = cur
            if live:
                o = b.get("o")
                if o is not None:
                    px = min(cur, o) if long else max(cur, o)
                px = round(px + slip, 2)
            return ("breakeven" if moved else "stop"), px, i
        if (b["h"] >= target) if long else (b["l"] <= target):
            return "target", (round(target + slip, 2) if live else target), i
        if breakeven_r is not None and not moved and risk > 0:
            trig = entry + breakeven_r * risk if long else entry - breakeven_r * risk
            if (b["h"] >= trig) if long else (b["l"] <= trig):
                cur, moved = entry, True
    lb = D[last] if not isinstance(D, dict) else D.get(last)
    px = lb["c"] if lb else entry
    return "close", (round(px + slip, 2) if (live and lb) else px), last


def history_replay(sessions, rule, last, side="buy"):
    """The plan's rule on every past full session: entry = the first bar after the
    opening range to close beyond it (up to the --until bar), then stop first, then
    target, bar by bar, else the close at --until."""
    long = side == "buy"
    n = rule["or_minutes"] // 5
    trades = []
    for d, D in sessions:
        oh, ol = opening_range(D, n)
        kk = next((i for i in range(n, last + 1) if (D[i]["c"] > oh if long else D[i]["c"] < ol)), None)
        if kk is None:
            continue
        e = round(D[kk]["c"], 2)
        s = rule_stop(rule, oh, ol, e, long)
        risk = (e - s) if long else (s - e)
        if risk <= 0:
            continue
        t = round(e + rule["target_r"] * risk, 2) if long else round(e - rule["target_r"] * risk, 2)
        oc, _px, _at = simulate_exit(D, kk + 1, last, e, s, t, side)
        oc = None if oc == "close" else oc
        cl = D[last]["c"]
        R = ((t - e) if long else (e - t)) / risk if oc == "target" else -1.0 if oc == "stop" else \
            ((cl - e) if long else (e - cl)) / risk
        trades.append({"date": d, "time": clock12(OPEN_MIN + 5 * (kk + 1)), "entry": e, "stop": s, "target": t,
                       "outcome": oc or "close", "R": round(R, 2)})

    win_cnt = sum(1 for x in trades if x["R"] > 0)
    win_rate = round(win_cnt / float(len(trades)) * 100.0, 1) if trades else 0.0
    pos_r = sum(x["R"] for x in trades if x["R"] > 0)
    neg_r = abs(sum(x["R"] for x in trades if x["R"] < 0))
    profit_factor = round(pos_r / neg_r, 2) if neg_r > 0 else (round(pos_r, 2) if pos_r > 0 else 0.0)

    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    for x in trades:
        cum_r += x["R"]
        if cum_r > peak_r:
            peak_r = cum_r
        dd = peak_r - cum_r
        if dd > max_dd_r:
            max_dd_r = dd

    r_vals = [x["R"] for x in trades]
    avg_r = round(statistics.mean(r_vals), 3) if trades else None
    sharpe = round(avg_r / statistics.stdev(r_vals), 2) if len(r_vals) > 1 and statistics.stdev(r_vals) > 0 else None

    return {
        "sessions": len(sessions), "triggered": len(trades),
        "target": sum(1 for x in trades if x["outcome"] == "target"),
        "stop": sum(1 for x in trades if x["outcome"] == "stop"),
        "close": sum(1 for x in trades if x["outcome"] == "close"),
        "green": win_cnt,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "expectancy": avg_r,
        "max_drawdown_r": round(max_dd_r, 2),
        "sharpe_ratio": sharpe,
        "avg_R": avg_r,
        "rule": rule, "trades": trades,
    }


# ---------------------------------------------------------------- the plan

def _num(v, what):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise TMError("the plan needs a number for %s, got %r" % (what, v))
    if not x > 0 or math.isinf(x):
        raise TMError("the plan's %s must be a positive price, got %r" % (what, v))
    return x


def load_plan(a, now_utc, default_market=None):
    """The plan from --plan (trader/plan.json) or from the flags, checked and normalized."""
    market = getattr(a, "market", None)
    if not market and getattr(a, "symbol", None):
        sym = a.symbol.upper()
        if sym.endswith((".NS", ".BO", "-EQ")) or ("-" in sym or "&" in sym):
            market = "IN"
    market = market or default_market or "US"
    if a.symbol:
        missing = [f for f in ("entry", "stop", "target", "entry_time") if getattr(a, f) is None]
        if missing:
            raise TMError("with --symbol also give %s" % ", ".join("--" + m.replace("_", "-") for m in missing))
        raw = {"symbol": a.symbol, "side": a.side, "date": a.date or to_local(now_utc, market=market).date().isoformat(),
               "entry": a.entry, "stop": a.stop, "target": a.target, "entry_time": a.entry_time,
               "setup": a.setup, "opening_range": {"minutes": a.or_minutes}, "stop_rule": a.stop_rule,
               "interval": "5m"}
        if market == "IN":
            raw["market"] = "IN"
        src = "flags"
    else:
        if not os.path.exists(a.plan):
            raise TMError("no plan at %s: run /trader-exit first, or pass --symbol --date --entry --stop "
                          "--target --entry-time" % a.plan)
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (a.plan, e))
        if not isinstance(raw, dict):
            raise TMError("%s is not a plan" % a.plan)
        if market == "IN" and "market" not in raw:
            raw["market"] = "IN"
        src = a.plan
    return normalize_plan(raw, src, market=market)


def normalize_plan(raw, src="flags", market=None):
    """A plan dict (trader/plan.json shape) -> the checked plan the time machine runs."""
    sym = str(raw.get("symbol") or "").strip().upper()
    if not re.match(r"^[A-Z0-9.\-&]{1,20}$", sym):
        raise TMError("the plan needs a ticker symbol, got %r" % raw.get("symbol"))
    if market is None:
        market = raw.get("market") or ("IN" if sym.endswith((".NS", ".BO", "-EQ")) or ("&" in sym or "-" in sym and not sym.endswith(".US")) else "US")
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    sess_bars = SESSION_BARS_IN if market == "IN" else SESSION_BARS
    side = str(raw.get("side") or "buy").lower()
    if side not in ("buy", "sell"):
        raise TMError("side must be buy or sell, got %r" % raw.get("side"))
    interval = str(raw.get("interval") or "5m")
    if interval != "5m":
        raise TMError("5-minute bars only (the plan says %s): Yahoo keeps 60 days of 5-min bars but only about "
                      "7 days of 1-min bars, too few sessions for a fair replay pool" % interval)
    try:
        date = datetime.date.fromisoformat(str(raw.get("date") or "")).isoformat()
    except ValueError:
        raise TMError("the plan needs a date like 2026-10-19, got %r" % raw.get("date"))
    entry, stop, target = (_num(raw.get(k), k) for k in ("entry", "stop", "target"))
    long = side == "buy"
    if long and not stop < entry < target:
        raise TMError("a buy needs stop < entry < target (got stop %s, entry %s, target %s)" % (stop, entry, target))
    if not long and not target < entry < stop:
        raise TMError("a sell needs target < entry < stop (got target %s, entry %s, stop %s)" % (target, entry, stop))
    k = None
    if raw.get("entry_time"):
        close_min = parse_clock(raw["entry_time"], "entry_time", market=market)
        if (close_min - open_min) % 5:
            raise TMError("entry_time %s is not on the 5-minute grid (use the bar's close, e.g. %s)"
                          % (raw["entry_time"], "09:30 AM" if market == "IN" else "10:15 AM"))
        k = (close_min - open_min) // 5 - 1
    if raw.get("entry_bar") is not None:
        try:
            kb = int(raw["entry_bar"])
        except (TypeError, ValueError):
            raise TMError("entry_bar must be a bar number, got %r" % raw["entry_bar"])
        if k is not None and kb != k:
            raise TMError("the plan disagrees with itself: entry_bar %d but entry_time %s is bar %d"
                          % (kb, raw["entry_time"], k))
        k = kb
    if k is None:
        raise TMError("the plan needs entry_time (the entry bar's close, e.g. 10:15 AM) or entry_bar")
    if not 0 <= k <= sess_bars - 2:
        start_lbl = "9:20 AM" if market == "IN" else "9:35 AM"
        end_lbl = "3:25 PM" if market == "IN" else "3:55 PM"
        raise TMError("the entry must close between %s and %s to leave bars to replay "
                      "(got %s)" % (start_lbl, end_lbl, clock12(open_min + 5 * (k + 1))))
    orng = raw.get("opening_range") or {}
    or_min = orng.get("minutes", 15) if isinstance(orng, dict) else 15
    try:
        or_min = int(or_min)
    except (TypeError, ValueError):
        raise TMError("opening_range.minutes must be a number")
    if or_min < 5 or or_min % 5 or or_min >= (sess_bars * 5):
        raise TMError("opening_range.minutes must be a multiple of 5 (got %s)" % or_min)
    risk = (entry - stop) if long else (stop - entry)
    res_plan = {
        "symbol": sym, "side": side, "date": date, "setup": str(raw.get("setup") or "orb"),
        "entry": entry, "entry_time": clock12(open_min + 5 * (k + 1)), "entry_bar": k,
        "stop": stop, "target": target, "risk_per_share": round(risk, 2),
        "target_r": round(((target - entry) if long else (entry - target)) / risk, 2),
        "opening_range": dict(orng, minutes=or_min) if isinstance(orng, dict) else {"minutes": or_min},
        "stop_rule": str(raw.get("stop_rule") or "auto"), "interval": "5m",
        "flat_by": raw.get("flat_by"), "from": src,
        "atr": raw.get("atr"), "trading_style": raw.get("trading_style"), "swing_bars": raw.get("swing_bars"),
    }
    if market == "IN":
        res_plan["market"] = "IN"
    if raw.get("last_data_timestamp"):
        res_plan["last_data_timestamp"] = raw["last_data_timestamp"]
    if raw.get("simulated_at"):
        res_plan["simulated_at"] = raw["simulated_at"]
    return res_plan


def resolve_rule(plan, entry_day):
    """The rule the history replay uses: orb, the plan's opening range, its stop rule
    (or_mid, or_low / or_high, or 'pct' = the plan's stop distance as a percent of
    the entry), and the plan's target R. 'auto' works the stop rule out from the
    plan day's own opening range. Intraday setups the scanner trades
    (SETUP_REPLAY) get a setup rule replayed with trader-entry's own evaluate().
    None for any other setup."""
    if plan["setup"].lower() in SETUP_REPLAY:
        return setup_rule(plan)
    if plan["setup"].lower() != "orb":
        return None
    long = plan["side"] == "buy"
    n = plan["opening_range"]["minutes"] // 5
    rule = {"setup": "orb", "or_minutes": plan["opening_range"]["minutes"], "stop_rule": plan["stop_rule"],
            "target_r": plan["target_r"],
            "stop_pct": round(100.0 * plan["risk_per_share"] / plan["entry"], 4)}
    far = "or_low" if long else "or_high"
    if rule["stop_rule"] == "auto":
        rule["stop_rule"] = "pct"
        if all(i in entry_day for i in range(n)):
            oh, ol = opening_range(entry_day, n)
            if abs(cents_away((oh + ol) / 2, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = "or_mid"
            elif abs(cents_away(ol if long else oh, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = far
    elif rule["stop_rule"] in ("or_low", "or_high") and rule["stop_rule"] != far:
        rule["stop_rule"] = "pct"
    elif rule["stop_rule"] not in ("or_mid", far):
        rule["stop_rule"] = "pct"
    if rule["stop_rule"] != "pct":
        del rule["stop_pct"]
    return rule


# ---------------------------------------------------------------- setup-aware history (intraday setups)

SETUP_REPLAY = ("breakout_intraday", "vwap_reclaim", "ema_alignment", "rsi_momentum")
SETUP_WINDOW_BARS = 18      # history triggers within +-90 minutes of the plan's entry bar
MIN_SETUP_TRADES = 8        # fewer than this in the window -> widen to the whole session
WARMUP_DAYS = 3             # prior days handed to evaluate() for EMA/RSI/ATR warm-up
ATR_BARS = 14               # same as trader-exit's ATR(14)
SWING_BARS = 6              # same as trader-exit's `--stop swing`
SWING_BUFFER_ATR = 0.1


def _import_skill(folder, name):
    d = os.path.join(os.path.dirname(_DIR), folder)
    if d not in sys.path:
        sys.path.insert(0, d)
    return __import__(name)


def setup_rule(plan):
    """History rule for an intraday setup: the plan's setup, its target R, and its
    stop rule -- k x ATR(14) when trader-exit planned an ATR stop (k = risk / ATR),
    else the plan's stop distance as a percent of the entry."""
    rule = {"setup": plan["setup"].lower(), "target_r": plan["target_r"], "window_bars": SETUP_WINDOW_BARS}
    atr = plan.get("atr")
    if atr and str(plan.get("stop_rule") or "").lower() in ("atr", "swing"):
        # Replay at the plan's own stop distance in volatility units (risk / ATR). Re-deriving a
        # swing stop per past session gave much tighter stops than the trades the budget gate
        # actually lets through (it over-predicted stop-outs ~3x on the 2026-11 holdout).
        rule["stop_rule"] = "atr"
        rule["stop_atr"] = round(plan["risk_per_share"] / float(atr), 3)
        rule["from_rule"] = str(plan.get("stop_rule")).lower()
    else:
        rule["stop_rule"] = "pct"
        rule["stop_pct"] = round(100.0 * plan["risk_per_share"] / plan["entry"], 4)
    return rule


def _session_atr(D, upto):
    """trader-exit's ATR(14): true range over the session's bars up to `upto`, first bar = its own range."""
    trs, prev = [], None
    for i in range(0, upto + 1):
        b = D[i] if not isinstance(D, dict) else D.get(i)
        if b is None:
            continue
        tr = b["h"] - b["l"]
        if prev is not None:
            tr = max(tr, abs(b["h"] - prev), abs(b["l"] - prev))
        trs.append(tr)
        prev = b["c"]
    use = trs[-ATR_BARS:]
    return sum(use) / len(use) if use else None


def _entry_chart(entry_mod, sym, days, dates, market):
    """trader-entry chart for the given dates from the time machine's own bars."""
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    ts, o, h, l, c, v = [], [], [], [], [], []
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        for sl in sorted(days[d]):
            b = days[d][sl]
            m = open_min + 5 * sl
            start = local_to_utc(datetime.datetime(dd.year, dd.month, dd.day, m // 60, m % 60), market=market)
            ts.append(int(start.replace(tzinfo=datetime.timezone.utc).timestamp()) if start.tzinfo is None
                      else int(start.timestamp()))
            o.append(b["o"]); h.append(b["h"]); l.append(b["l"]); c.append(b["c"]); v.append(b.get("v") or 0)
    meta = {"symbol": sym, "dataGranularity": "5m", "regularMarketPrice": c[-1] if c else None}
    v8 = {"chart": {"result": [{"meta": meta, "timestamp": ts, "indicators": {"quote": [
        {"open": o, "high": h, "low": l, "close": c, "volume": v}]}}], "error": None}}
    chart = entry_mod.parse_chart(json.dumps(v8), sym)
    chart.update(market=market, provider="offline", source="offline", data_tier="HISTORICAL",
                 provider_data_status="HISTORICAL", is_live=False, is_offline=True)
    return chart


def setup_history_replay(days, sessions, rule, plan, last):
    """The plan's own intraday setup on every past full session, through
    trader-entry's evaluate() -- the same function the live scanner calls.

    A trade is a fresh ENTRY CONFIRMED, actionable trigger at its own bar close,
    within +-SETUP_WINDOW_BARS of the plan's entry bar (widened to the whole session
    when that gives fewer than MIN_SETUP_TRADES). Entry = the trigger close, stop by
    the plan's rule (ATR multiple or percent), target = the plan's R, then
    simulate_exit() bar by bar for the SAME number of bars the plan has left (its
    entry bar to --until), so a late entry is judged on a late-entry horizon even
    when the history trigger came in the morning. Only sessions strictly before
    the plan's date are used, and evaluate() trims every bar after its own clock."""
    market = plan.get("market") or "US"
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    long = plan["side"] == "buy"
    try:
        entry_mod = _import_skill("trader-entry", "entry")
        cfg = entry_mod.read_config(None, market=market)
    except Exception as e:
        return {"sessions": len(sessions), "triggered": 0, "rule": None, "trades": [],
                "note": "skipped: trader-entry is unavailable (%s)" % e}
    all_dates = sorted(days)
    k = plan["entry_bar"]
    cutoff_bar = last - 1
    nea = cfg.get("no_entries_after")
    if nea:
        try:
            cutoff_bar = min(cutoff_bar, (parse_clock(nea, "no_entries_after", market=market) - open_min) // 5 - 1)
        except Exception:
            pass

    def run(lo, hi):
        trades = []
        for d, D in sessions:
            i = all_dates.index(d)
            if i < WARMUP_DAYS:
                continue
            chart = _entry_chart(entry_mod, plan["symbol"], days, all_dates[i - WARMUP_DAYS:i + 1], market)
            dd = datetime.date.fromisoformat(d)
            seen = set()
            for sl in range(max(1, lo), min(hi, cutoff_bar) + 1):
                m = open_min + 5 * (sl + 1)
                now = local_to_utc(datetime.datetime(dd.year, dd.month, dd.day, m // 60, m % 60), market=market)
                try:
                    res = entry_mod.evaluate(chart, now, setup=rule["setup"], interval="5m", cfg=cfg, market=market,
                                             trading_style="intraday")
                except Exception:
                    continue
                dec = res.get("decision") or {}
                tr = res.get("trigger") or {}
                if res.get("decision_state") != "ENTRY CONFIRMED" or not dec.get("actionable"):
                    continue
                if tr.get("close_time") != clock24(m) or tr.get("close_time") in seen:
                    continue
                seen.add(tr.get("close_time"))
                e = float(dec.get("entry_reference") or D[sl]["c"])
                if rule["stop_rule"] == "atr":
                    a = _session_atr(D, sl)
                    if not a:
                        continue
                    st = cents_away(e - rule["stop_atr"] * a if long else e + rule["stop_atr"] * a, long)
                elif rule["stop_rule"] == "swing":
                    a = _session_atr(D, sl)
                    lows = [D[j]["l"] for j in range(max(0, sl - rule["swing_bars"] + 1), sl + 1) if j < len(D)]
                    if not a or not lows or not long:
                        continue
                    st = cents_away(min(lows) - SWING_BUFFER_ATR * a, long)
                else:
                    frac = rule["stop_pct"] / 100.0
                    st = cents_away(e * (1 - frac) if long else e * (1 + frac), long)
                risk = (e - st) if long else (st - e)
                if risk <= 0:
                    continue
                t = round(e + rule["target_r"] * risk, 2) if long else round(e - rule["target_r"] * risk, 2)
                # same horizon as the plan: a 2:55 PM entry gets the same 5 bars a morning trigger does
                oc, px, _ = simulate_exit(D, sl + 1, min(last, sl + horizon), e, st, t, plan["side"])
                R = ((px - e) if long else (e - px)) / risk
                trades.append({"date": d, "time": clock12(m), "entry": round(e, 2), "stop": st, "target": t,
                               "outcome": oc, "R": round(R, 2)})
        return trades

    horizon = last - k
    w = rule.get("window_bars", SETUP_WINDOW_BARS)
    trades = run(k - w, k + w)
    scope = "within %d minutes of %s" % (5 * w, plan["entry_time"])
    if len(trades) < MIN_SETUP_TRADES:
        trades = run(1, cutoff_bar)
        scope = "any time of day (fewer than %d in the +-%d-minute window)" % (MIN_SETUP_TRADES, 5 * w)
    out = _summarize_history(trades, len(sessions), rule)
    out["scope"] = scope
    return out


def _summarize_history(trades, n_sessions, rule):
    win_cnt = sum(1 for x in trades if x["R"] > 0)
    r_vals = [x["R"] for x in trades]
    avg_r = round(statistics.mean(r_vals), 3) if trades else None
    return {"sessions": n_sessions, "triggered": len(trades),
            "target": sum(1 for x in trades if x["outcome"] == "target"),
            "stop": sum(1 for x in trades if x["outcome"] == "stop"),
            "close": sum(1 for x in trades if x["outcome"] == "close"),
            "green": win_cnt, "win_rate": round(100.0 * win_cnt / len(trades), 1) if trades else 0.0,
            "avg_R": avg_r, "expectancy": avg_r, "rule": rule, "trades": trades}


def cost_in_r(plan, cfg_path=None):
    """Round-trip Indian charges for this plan as a fraction of its rupee risk, at the
    qty trader-budget would size (size_trade gives qty even when it refuses on R:R).
    None outside India or when sizing is unavailable."""
    if (plan.get("market") or "US") != "IN":
        return None
    try:
        size = _import_skill("trader-budget", "size")
        cfg = size.load_config(cfg_path, market="IN")
        sp = {"symbol": plan["symbol"], "side": plan["side"], "entry": plan["entry"], "stop": plan["stop"],
              "target": plan["target"], "asset_type": "EQUITY", "trading_style": plan.get("trading_style") or "intraday",
              "market": "IN", "exchange": "NSE", "currency": "INR"}
        r = size.size_trade(sp, cfg, today=plan["date"], market="IN", trading_style=sp["trading_style"], exchange="NSE")
        q = r.get("qty") or 0
        cost = (r.get("transaction_costs") or {}).get("total")
        if not q or cost is None:
            return None
        return round(float(cost) / (q * plan["risk_per_share"]), 4)
    except Exception:
        return None


def prediction_of(mc, cost_r=None):
    """The odds the verdict uses: the Monte Carlo (replayed to flat-by for an intraday
    plan), plus average R after estimated charges when known.

    The setup's own per-stock history is reported but deliberately NOT blended in:
    on the 2026-09..11 NIFTY200 holdout (scripts/backtest_intraday.py calibrate) its
    ~25 trades per stock were noisier than the Monte Carlo and every blend weight
    scored worse (Brier 0.28 -> 0.35 swing stop, 0.515 -> 0.535 ATR stop), while ending
    the replay at flat-by improved it slightly."""
    out = {"p_target": mc["p_target"], "p_stop": mc["p_stop"], "p_neither": mc["p_neither"],
           "avg_R": mc["avg_R"], "source": "Monte Carlo to %s" % (mc.get("until") or "the close"),
           "r_at_target": mc.get("r_at_target"), "until": mc.get("until")}
    if cost_r is not None:
        out["avg_R_net"] = round(mc["avg_R"] - cost_r, 3)
        out["cost_R"] = cost_r
    return out


# ---------------------------------------------------------------- the run

def _until12(mc):
    t = mc.get("until") or "16:00"
    return clock12(int(t[:2]) * 60 + int(t[3:]))


def lean(mc):
    """(gap, share, break_even): the target's share of the replays that hit one side,
    minus the share that breaks even at the target's R. None when nothing hit a side."""
    pt, ps = mc["p_target"], mc["p_stop"]
    if pt + ps <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    return share - even, share, even


def verdict(mc):
    """One line from the numbers, see the docstring for the thresholds."""
    pt, ps = mc["p_target"], mc["p_stop"]
    lv = lean(mc)
    if lv is None:
        return "No replay reached the target or the stop by %s: the price at %s decides every one." % (
            _until12(mc), _until12(mc))
    d, share, even = lv
    r = mc.get("r_at_target") or 1.0
    one_r = abs(r - 1.0) < 0.005
    if abs(d) < COIN_FLIP:
        head = "Close to a coin flip" if one_r else "Close to break-even"
    elif abs(d) < STRONG:
        head = "Leans toward the target" if d > 0 else "Leans toward the stop"
    else:
        head = "Strongly toward the target" if d > 0 else "Strongly toward the stop"
    odds = "target first %.1f %% vs stop first %.1f %%" % (100 * pt, 100 * ps)
    if one_r:
        return "%s: %s." % (head, odds)
    return ("%s: at %gR the target has to come first in %.0f %% of the replays that hit one side; "
            "it did in %.0f %% (%s)." % (head, round(r, 2), 100 * even, 100 * share, odds))


def verdict_notes(mc):
    """The lines printed right below the verdict, so nothing reads as one-sided."""
    notes = []
    pn = mc.get("p_neither", 0)
    if pn > MANY_NEITHER and lean(mc) is not None:
        notes.append("%.1f %% of the replays hit neither by %s; the price at %s decides those."
                     % (100 * pn, _until12(mc), _until12(mc)))
    lv = lean(mc)
    avg = mc.get("avg_R")
    if lv and abs(lv[0]) >= COIN_FLIP and avg is not None and avg != 0 and (avg > 0) != (lv[0] > 0):
        notes.append("Average R is %+.3f all the same: the replays that hit neither pull it the other way." % avg)
    return notes


def _bars_from_provider_payload(payload, sym, now_utc, market="IN"):
    """Convert standardized data_in intraday payload into (meta, bars, dropped) for time_machine."""
    meta = dict(payload.get("meta") or {})
    if payload.get("symbol") and "symbol" not in meta:
        meta["symbol"] = payload["symbol"]
    if payload.get("timestamp") and "regularMarketTime" not in meta:
        meta["regularMarketTime"] = payload["timestamp"]
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    sess_bars = SESSION_BARS_IN if market == "IN" else SESSION_BARS
    as_of = now_utc
    rmt = meta.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and utc_of(rmt) < as_of:
        as_of = utc_of(rmt)
    dropped = dict(payload.get("dropped") or {"no_price": 0, "off_grid": 0, "not_complete": 0, "outside_hours": 0})
    bars = {}
    for b in payload.get("bars") or []:
        ts = b.get("ts") if b.get("ts") is not None else b.get("t")
        o, h, l, c = b.get("o"), b.get("h"), b.get("l"), b.get("c")
        if ts is None or None in (o, h, l, c):
            continue
        ts = int(ts)
        if ts % INTERVAL:
            continue
        start = utc_of(ts)
        local = to_local(start, market=market)
        mins = local.hour * 60 + local.minute - open_min
        if mins < 0 or mins >= sess_bars * 5:
            continue
        if start + datetime.timedelta(seconds=INTERVAL) > as_of:
            continue
        bars[ts] = {
            "date": b.get("date") or local.date().isoformat(),
            "slot": mins // 5,
            "start": b.get("start") or local.strftime("%H:%M"),
            "o": float(o),
            "h": float(h),
            "l": float(l),
            "c": float(c),
            "v": int(b.get("v") or 0),
        }
    return meta, [bars[t] for t in sorted(bars)], dropped


def time_machine(text, plan, now_utc, replays=10000, seed=19, window=2, until=None, source="yahoo", simulated=False):
    """Chart JSON text (or normalized data_in payload) + a normalized plan -> the timemachine.json document."""
    if not 1 <= replays <= 1000000:
        raise TMError("--replays must be between 1 and 1,000,000")
    if not 0 <= window <= 10:
        raise TMError("--window must be between 0 and 10 bars")
    sym = plan["symbol"]
    market = plan.get("market") or ("IN" if sym.endswith((".NS", ".BO", "-EQ")) or ("-" in sym or "&" in sym) else "US")
    open_min = OPEN_MIN_IN if market == "IN" else OPEN_MIN
    close_min = CLOSE_MIN_IN if market == "IN" else CLOSE_MIN
    sess_bars = SESSION_BARS_IN if market == "IN" else SESSION_BARS
    tz_label = "IST" if market == "IN" else "ET"
    if isinstance(text, dict) and "bars" in text:
        meta, bars, dropped = _bars_from_provider_payload(text, sym, now_utc, market=market)
        source = text.get("provider") or source
        provider_status = text.get("data_status")
    else:
        result = chart_result(text, sym)
        meta, bars, dropped = parse_bars(result, now_utc, market=market)
        provider_status = None
    msym = str(meta.get("symbol") or "").upper()
    msym_clean = msym.split(".")[0] if market == "IN" else msym
    if msym and msym != sym.replace(".", "-") and msym != sym and msym_clean != sym:
        raise TMError("the data is for %s but the plan is for %s" % (msym, sym))
    gran = meta.get("dataGranularity")
    if gran and gran != "5m":
        raise TMError("the data has %s bars; the time machine needs 5-minute bars" % gran)
    if bars and (simulated or market == "IN") and now_utc is not None:
        bars = [b for b in bars if _bar_end_utc(b, market=market) <= now_utc]
    if not bars:
        raise TMError("no complete 5-minute bars for %s in the data" % sym)
    k = plan["entry_bar"]
    early = False if market == "IN" else (plan["date"] in NYSE_EARLY_CLOSE)
    end_min = EARLY_MIN if early else close_min
    if until is None and plan.get("flat_by") and market == "IN":
        until = plan["flat_by"]        # an intraday plan is flat by then: replay to that bar, not the close
    until_min = end_min if until is None else parse_clock(until, "--until", market=market)
    if (until_min - open_min) % 5 or until_min > end_min:
        raise TMError("--until must be on the 5-minute grid and no later than %s%s"
                      % (clock12(end_min), " (an early close)" if early else ""))
    last = (until_min - open_min) // 5 - 1
    if last <= k:
        raise TMError("--until %s leaves nothing to replay after the %s entry" % (clock12(until_min),
                                                                             plan["entry_time"]))
    days = split_sessions(bars)
    entry_day = days.get(plan["date"], {})
    if k not in entry_day:
        reason = ("no bars for that day" if not entry_day else
                  "the data stops at the %s bar" % entry_day[max(entry_day)]["start"])
        raise TMError("the entry is not in the data: no complete %s bar (closing %s) on %s for %s (%s)"
                      % (clock24(open_min + 5 * k), plan["entry_time"], plan["date"], sym, reason))
    eb = entry_day[k]
    warn = []
    if not eb["l"] - 0.01 <= plan["entry"] <= eb["h"] + 0.01:
        warn.append("the plan's entry %.2f is outside that bar's range %.2f to %.2f"
                    % (plan["entry"], eb["l"], eb["h"]))
    sessions, short = full_sessions(days, plan["date"], market=market)
    if len(sessions) < MIN_SESSIONS:
        raise TMError("only %d full session(s) of %s before %s in the data; the time machine needs at least %d"
                      % (len(sessions), sym, plan["date"], MIN_SESSIONS))
    pool = build_pool(sessions, sess_bars=sess_bars)
    mc = simulate(pool, plan["entry"], plan["stop"], plan["target"], k, last, replays, seed, window, plan["side"])
    mc = dict(mc, until=clock24(until_min), pool_sessions=len(sessions), pool_from=sessions[0][0],
              pool_to=sessions[-1][0],
              band_times=[clock24(open_min + 5 * (j + 1)) for j in range(k, last + 1)])
    rule = resolve_rule(plan, entry_day)
    plan_out = {kk: v for kk, v in plan.items() if v is not None}
    if rule and rule.get("setup") in SETUP_REPLAY:
        history = setup_history_replay(days, sessions, rule, plan, last)
    elif rule:
        plan_out["stop_rule"] = rule["stop_rule"]
        history = history_replay(sessions, rule, last, plan["side"])
    else:
        history = {"sessions": len(sessions), "triggered": 0, "rule": None, "trades": [],
                   "note": "skipped: the history replay knows the opening-range breakout (orb) only, "
                           "this plan's setup is %r" % plan["setup"]}
    cost_r = cost_in_r(plan) if market == "IN" else None
    if cost_r is not None:
        mc["avg_R_net"] = round(mc["avg_R"] - cost_r, 3)
        if history.get("avg_R") is not None:
            history["avg_R_net"] = round(history["avg_R"] - cost_r, 3)
    prediction = prediction_of(mc, cost_r)
    last_bar = bars[-1]
    last_ts_utc = _bar_end_utc(last_bar, market=market)
    if now_utc is not None and last_ts_utc > now_utc:
        last_ts_utc = now_utc
    last_data_iso = _market_iso(last_ts_utc, market=market)
    out = {
        "created_by": "trader-timemachine",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "provider": source,
        "last_data_timestamp": last_data_iso,
        "data": {"symbol": msym or sym, "interval": "5m", "range": "60d",
                 "last_bar": "%s %s %s" % (last_bar["date"], last_bar["start"], tz_label),
                 "last_data_timestamp": last_data_iso,
                 "dropped": dropped, "short_sessions_left_out": short},
        "plan": plan_out,
        "mc": mc,
        "history": history,
        "verdict": verdict(mc),
        "verdict_notes": verdict_notes(mc),
        "prediction": prediction,
        "warnings": warn,
        "note": ("A simulation built from %s's own last %d full sessions. It is not a prediction: earnings, "
                 "news and halts can do things those sessions never did. Same seed, same numbers." % (sym, len(sessions))),
    }
    if market == "IN":
        out["market"] = "IN"
        out["currency"] = "INR"
    if simulated or plan.get("simulated_at"):
        out["simulated_at"] = _market_iso(now_utc, market=market) if simulated else plan.get("simulated_at")
    if provider_status:
        out["data_status"] = provider_status
    return out


# ---------------------------------------------------------------- output

def pc(x):
    return "%.1f %%" % (100.0 * x)


def report(doc):
    p, m, h = doc["plan"], doc["mc"], doc["history"]
    long = p["side"] == "buy"
    until = clock12(int(m["until"][:2]) * 60 + int(m["until"][3:]))
    wd = WEEKDAYS[datetime.date.fromisoformat(p["date"]).weekday()]
    r = p["target_r"]
    lines = [
        "%s %s, %s %s: entry %.2f at %s (bar %d), stop %.2f, target %.2f (%sR, risk %.2f a share)."
        % (p["symbol"], p["side"], wd, p["date"], p["entry"], p["entry_time"], p["entry_bar"], p["stop"],
           p["target"], ("%g" % r), p["risk_per_share"]),
        "%s replays of the rest of the session, %s to %s (%d five-minute bars), seed %d."
        % ("{:,}".format(m["replays"]), p["entry_time"], until, m["bars_left"], m["seed"]),
        "Each bar is drawn whole from %s's own 5-min bars at the same time of day (+-%d bars) over its last "
        "%d full sessions (%s to %s)." % (p["symbol"], m["window"], m["pool_sessions"], m["pool_from"], m["pool_to"]),
        "",
        "  target first   %s" % pc(m["p_target"]),
        "  stop first     %s" % pc(m["p_stop"]),
        "  neither        %-8s still open at %s" % (pc(m["p_neither"]), until),
        "  green          %-8s target first, or %s the entry at %s" % (pc(m["p_green"]),
                                                                       "above" if long else "below", until),
        "",
        "  Price at %s: median %.2f, 90 %% of replays between %.2f and %.2f."
        % (until, m["median_close"], m["p5_close"], m["p95_close"]),
        "  Average R: %+.3f (R = the %.2f risk: %sR at the target, -1R at the stop)."
        % (m["avg_R"], p["risk_per_share"], ("+%g" % m["r_at_target"]), ),
        "",
    ]
    if h.get("rule") and h["rule"].get("setup") in SETUP_REPLAY:
        ru = h["rule"]
        stop_words = ("%g x ATR(14)" % ru["stop_atr"]) if ru["stop_rule"] == "atr" else (
            ("the %d-bar swing low" % ru["swing_bars"]) if ru["stop_rule"] == "swing" else
            "%.2f %% from the entry" % ru.get("stop_pct", 0))
        if h["triggered"]:
            lines.append("History: %s confirmed (trader-entry's own rule) %d times in those %d real sessions, %s; "
                         "stop %s, %gR target: %d target, %d stop, %d neither. Average R %+.3f%s."
                         % (ru["setup"], h["triggered"], h["sessions"], h.get("scope", ""), stop_words, ru["target_r"],
                            h["target"], h["stop"], h["close"], h["avg_R"],
                            (", %+.3f after charges" % h["avg_R_net"]) if h.get("avg_R_net") is not None else ""))
        else:
            lines.append("History: %s never confirmed in those %d sessions." % (ru["setup"], h["sessions"]))
    elif h.get("rule"):
        ru = h["rule"]
        stop_words = {"or_mid": "opening-range midpoint", "or_low": "opening-range low",
                      "or_high": "opening-range high"}.get(ru["stop_rule"],
                                                           "%.2f %% from the entry" % ru.get("stop_pct", 0))
        if h["triggered"]:
            lines.append("History: the same rule (%d-min opening range, stop at the %s, %gR target) on each of "
                         "those %d real sessions fired %d times: %d target, %d stop, %d neither. Average R %+.3f."
                         % (ru["or_minutes"], stop_words, ru["target_r"], h["sessions"], h["triggered"],
                            h["target"], h["stop"], h["close"], h["avg_R"]))
        else:
            lines.append("History: the same rule never fired in those %d sessions." % h["sessions"])
    else:
        lines.append("History: " + h.get("note", "skipped."))
    pr = doc.get("prediction") or {}
    if h.get("rule") and h["rule"].get("setup") in SETUP_REPLAY and h.get("triggered"):
        lines.append("  (a small per-stock sample: shown for context, not used in the odds -- it predicted worse "
                     "than the replays in testing)")
    if pr.get("avg_R_net") is not None:
        lines.append("After estimated Indian charges (%.3fR a trade) the average R is %+.3f."
                     % (pr["cost_R"], pr["avg_R_net"]))
    lines += ["", doc["verdict"]] + list(doc.get("verdict_notes") or []) + [""]
    for w in doc.get("warnings") or []:
        lines.append("Note: " + w + ".")
    if doc["data"]["short_sessions_left_out"]:
        lines.append("Left out %d short session(s) (half days or gaps): %s."
                     % (len(doc["data"]["short_sessions_left_out"]),
                        ", ".join(x["date"] for x in doc["data"]["short_sessions_left_out"])))
    lines.append(doc["note"] + " Repeat this run with --seed %d." % m["seed"])
    return lines


def render_chart(doc, height=17):
    """ASCII fan chart of the bands: one column per 5-min bar."""
    p, m = doc["plan"], doc["mc"]
    bands, times = m["bands"], m["band_times"]
    lo = min([b[0] for b in bands] + [p["stop"], p["target"]])
    hi = max([b[4] for b in bands] + [p["stop"], p["target"]])
    pad = (hi - lo) * 0.04 or 0.01
    lo, hi = lo - pad, hi + pad
    step = (hi - lo) / (height - 1)

    def row(price):
        return max(0, min(height - 1, int(round((hi - price) / step))))
    grid = [[" "] * len(bands) for _ in range(height)]
    for j, b in enumerate(bands):
        r5, r25, r50, r75, r95 = [row(x) for x in b]
        for r in range(r95, r5 + 1):
            grid[r][j] = "."
        for r in range(r75, r25 + 1):
            grid[r][j] = ":"
        grid[r50][j] = "*"
    marks = {row(p["target"]): "target", row(p["stop"]): "stop"}
    if row(p["entry"]) not in marks:
        marks[row(p["entry"])] = "entry"
    for r in (row(p["target"]), row(p["stop"])):
        grid[r] = ["-" if ch == " " else ch for ch in grid[r]]
    out = ["%s %s, %s replay paths from the %s entry (seed %d)" % (
        p["symbol"], p["date"], "{:,}".format(m.get("band_paths", BAND_PATHS)), p["entry_time"], m["seed"])]
    for r in range(height):
        label = marks.get(r)
        price = {"target": p["target"], "stop": p["stop"], "entry": p["entry"]}.get(label, hi - r * step)
        left = ("%9.2f |" % price) if (label or r in (0, height - 1)) else "          |"
        out.append(left + "".join(grid[r]) + ("  " + label if label else ""))
    axis = [" "] * len(bands)
    for j in sorted({0, len(bands) // 2, len(bands) - 1}):
        t = times[j]
        hh, mm = int(t[:2]), t[3:]
        lab = "%d:%s" % (hh % 12 or 12, mm)
        s = max(0, min(j, len(bands) - len(lab)))
        axis[s:s + len(lab)] = list(lab)
    out.append("          +" + "-" * len(bands))
    out.append("           " + "".join(axis))
    out.append("* median   : middle half of the paths   . 90 % of the paths   - stop and target")
    return out


# ---------------------------------------------------------------- commands

def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")


_ORIG_FETCH_CHART = fetch_chart


def _to_ist_aware(now_utc):
    if now_utc is None or data_in is None:
        return None
    if getattr(now_utc, "tzinfo", None) is None:
        return now_utc.replace(tzinfo=datetime.timezone.utc).astimezone(data_in.calendar_in.IST)
    return now_utc.astimezone(data_in.calendar_in.IST)


def _read_cfg_dict(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _peek_plan_market(a):
    if not getattr(a, "symbol", None) and getattr(a, "plan", None) and os.path.exists(a.plan):
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                if raw.get("market") in ("US", "IN"):
                    return raw["market"]
                if raw.get("exchange") in ("NSE", "BSE"):
                    return "IN"
                sym = str(raw.get("symbol") or "").upper()
                if sym.endswith((".NS", ".BO", "-EQ")) or ("-" in sym or "&" in sym):
                    return "IN"
        except (OSError, ValueError, TypeError):
            pass
    return None


def compute(a):
    cfg = _read_cfg_dict(getattr(a, "config", "trader/config.json"))
    market = getattr(a, "market", None)
    if not market and getattr(a, "symbol", None):
        sym = a.symbol.upper()
        if sym.endswith((".NS", ".BO", "-EQ")) or ("-" in sym or "&" in sym):
            market = "IN"
    if not market:
        market = _peek_plan_market(a) or cfg.get("market")
    market = market or "US"
    now = parse_now(a.now, market=market)
    plan = load_plan(a, now, default_market=market)
    plan_market = plan.get("market") or market
    if getattr(a, "now", None) and plan_market != market:
        now = parse_now(a.now, market=plan_market)
    if getattr(a, "now", None):
        if plan.get("last_data_timestamp"):
            p_ts = _parse_utc(plan["last_data_timestamp"], market=plan_market)
            if p_ts is not None and p_ts > now:
                raise TMError("look-ahead blocked: plan %s uses data from %s, after --now %s"
                              % (plan.get("from", "plan"), plan["last_data_timestamp"],
                                 _market_iso(now, market=plan_market)))
        p_date = datetime.date.fromisoformat(plan["date"])
        now_local = to_local(now, market=plan_market)
        if p_date > now_local.date():
            raise TMError("look-ahead blocked: plan date %s is after --now %s"
                          % (plan["date"], _market_iso(now, market=plan_market)))
        if plan.get("entry_time"):
            cmin = parse_clock(plan["entry_time"], "entry_time", market=plan_market)
            entry_utc = local_to_utc(datetime.datetime(p_date.year, p_date.month, p_date.day, cmin // 60, cmin % 60),
                                     market=plan_market)
            if entry_utc > now:
                raise TMError("look-ahead blocked: plan entry %s %s is after --now %s"
                              % (plan["date"], plan["entry_time"], _market_iso(now, market=plan_market)))
    if a.offline:
        text, source = read_offline(a.offline, plan["symbol"]), "offline"
    elif plan_market == "IN" and data_in is not None:
        try:
            prov = data_in.get_provider(config=cfg)
        except Exception as e:
            raise TMError("Market data provider error: %s" % e)
        if prov.provider_name == "yahoo" and fetch_chart is not _ORIG_FETCH_CHART:
            text, source = fetch_chart(plan["symbol"]), "yahoo"
        else:
            exch = cfg.get("exchange") or "NSE"
            try:
                text = prov.get_intraday_data(
                    plan["symbol"],
                    interval="5m",
                    range_str="60d",
                    exchange=exch,
                    now=_to_ist_aware(now),
                )
            except Exception as e:
                raise TMError(str(e))
            source = prov.provider_name
    else:
        text, source = fetch_chart(plan["symbol"]), "yahoo"
    return time_machine(text, plan, now, a.replays, a.seed, a.window, a.until, source,
                        simulated=bool(getattr(a, "now", None)))


def cmd_run(a):
    doc = compute(a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        slim = dict(doc, mc={k: v for k, v in doc["mc"].items() if k != "sample_paths"})
        print(json.dumps(slim, indent=2))
    else:
        print("\n".join(report(doc)))
        if a.write:
            print("Wrote %s." % a.write)
        print("Next: /trader-budget sizes it to your budget and your max loss per trade.")
    return 0


def cmd_chart(a):
    if a.from_file:
        if not os.path.exists(a.from_file):
            raise TMError("no %s: run timemachine.py run --write first" % a.from_file)
        try:
            with open(a.from_file, encoding="utf-8") as fh:
                doc = json.load(fh)
            doc["mc"]["bands"]
        except (ValueError, KeyError, TypeError):
            raise TMError("%s is not a time machine result" % a.from_file)
    else:
        doc = compute(a)
    print("\n".join(render_chart(doc)))
    print("\n".join([doc.get("verdict", "")] + list(doc.get("verdict_notes") or [])))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Time Machine: replay a planned day trade (trader-timemachine).")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--plan", default="trader/plan.json", help="the plan from trader-exit")
        p.add_argument("--symbol", help="or give the plan as flags: ticker")
        p.add_argument("--side", default="buy", choices=["buy", "sell"])
        p.add_argument("--date", help="the plan's day, YYYY-MM-DD (default today, market time)")
        p.add_argument("--entry", type=float)
        p.add_argument("--stop", type=float)
        p.add_argument("--target", type=float)
        p.add_argument("--entry-time", help='the entry bar\'s close, e.g. "10:15 AM"')
        p.add_argument("--setup", default="orb")
        p.add_argument("--or-minutes", type=int, default=15)
        p.add_argument("--stop-rule", default="auto", choices=["auto", "or_mid", "or_low", "or_high", "pct"])
        p.add_argument("--replays", type=int, default=10000)
        p.add_argument("--seed", type=int, default=19)
        p.add_argument("--window", type=int, default=2, help="draw from the same time of day +- this many bars")
        p.add_argument("--until", help="end each replay at this time (default market close: 16:00 ET or 15:30 IST)")
        p.add_argument("--offline", metavar="FILE", help="a saved Yahoo chart JSON (.json or .json.gz), no network")
        p.add_argument("--config", default="trader/config.json", help="optional trader config JSON")
        p.add_argument("--market", choices=["US", "IN"], help="market profile: US (default) or IN")
        p.add_argument("--now", help='override the application clock to this market time for backtests/tests ("2026-10-19 10:15", or ISO with Z)')

    p = sub.add_parser("run", help="replay the plan: 10,000 simulated sessions plus the history")
    common(p)
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="save the result (default trader/timemachine.json)")
    p = sub.add_parser("chart", help="ASCII fan chart of the replays")
    common(p)
    p.add_argument("--from", dest="from_file", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="draw a saved result instead of running again")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"run": cmd_run, "chart": cmd_chart}[a.cmd](a)
    except TMError as e:
        print("timemachine.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
