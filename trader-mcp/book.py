#!/usr/bin/env python3
"""AI paper trading book -- the engine behind trader-mcp/server.py (MCP tools for an AI trader).

The AI analyses and DECIDES; this module EXECUTES on paper, and only what the deterministic engine
allows. It adds no financial logic of its own:
  * sizing     -> trader-budget/size.py size_trade() + build_order()   (same as the real pipeline)
  * risk gate  -> trader-risk/check.py check()                        (must PASS the exact order)
  * charges    -> trader-budget calculate_indian_transaction_charges()
  * option buys-> trader-options specialist signals that are SIGNAL VALIDATED + actionable
The AI can't change a stop, a limit or a verdict: it picks among PASSing trades and writes why.

Two SEPARATE pools, Rs 1,00,000 each (config `budget`; user rule 2026-11-19):
  * trading   -- intraday equity (flat by 15:20) and intraday option buys
  * investing -- multi-day equity (positional, up to `max_hold_days`)
Each pool keeps its own broker-style order records, so trader-risk's daily loss / trades-per-day
limits apply per pool.

PAPER ONLY. Indian trading is paper-only at the schema level and Upstox is read-only: nothing here
routes an order anywhere. Fills are simulated at the live quote with one tick of slippage.

State: trader/state/ai_book.json  {positions, orders, previews, journal}
"""

import datetime
import hashlib
import json
import os
import subprocess
import sys
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("trader-alerts", "trader-budget", "trader-risk", "trader-options", "trader-timemachine", "config", "scripts"):
    _p = os.path.join(BASE_DIR, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import size  # noqa: E402  (trader-budget/size.py)
import check as risk  # noqa: E402  (trader-risk/check.py)
import capital  # noqa: E402  (scripts/capital.py: ENFORCE switch for the pool caps)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
BOOK_PATH = os.path.join(BASE_DIR, "trader", "state", "ai_book.json")
POOLS = {"trading": "intraday", "investing": "positional"}
PREVIEW_TTL_MIN = 10          # a preview must be placed within this many minutes, else re-preview
TICK = 0.05                   # NSE equity / option tick for the paper slippage
MAX_DRIFT_R = 0.25            # refuse a fill this far (in R) above the previewed entry: it is a new trade
FLAT_BY = datetime.time(15, 20)
MAX_HOLD_DAYS = 60
# Quick-profit style for the TRADING pool (user decision 2026-11-28): intraday equity and option buys need
# net reward:risk >= 1.0 after charges instead of the config's 2.0, so a realistic intraday target (and
# booking profit early with close_position) is allowed. The investing pool keeps the config minimum.
# Per-trade loss, daily loss, trades/day, long-only and paper-only are unchanged. 1.0 is the schema's floor.
TRADING_MIN_RR = 1.0
# Trading-pool equity longs only while NIFTY is up (user OK 2026-11-28): last completed 5m close above the
# session open AND above the EMA20 of 5m closes. Best variant of the 6-month quick-profit replay
# (-Rs 2.7k vs -Rs 41k unfiltered, May 28..Nov 26 2026). Fails closed when NIFTY bars are missing.
NIFTY_UP_REQUIRED = True
NIFTY_EMA = 20
# PAUSED 2026-12-01 (council review, user approved P0): NIFTY/NIFTY200 drift DOWN from open to close on average
# (all equity return is overnight), and a book-faithful 1y replay of the quick-profit plan lost Rs 9.5k over 521
# trades; option buys don't fit the Rs 2,000 per-trade stop. The AI keeps deciding in SHADOW mode (shadow_trade:
# scored, never filled) until its shadow record shows skill. Flip only after a date-split replay passes.
TRADING_EQUITY_ENABLED = False
TRADING_OPTIONS_ENABLED = False
# The investing pool is run by RULES (scripts/momentum_basket.py, source="rule"), not by AI picks.
INVESTING_AI_ENABLED = False
SHADOW_CHARGE_INR = None     # None = estimate each shadow trade's charges with trader-budget at a Rs 2,000-risk size
_LOCK = threading.Lock()


class _BookLock(object):
    """In-process lock + an flock on <book>.lock, so the MCP server (the AI's process) and ai_trader.py's mark
    thread never interleave a load -> modify -> save of the same book file (lost-write race)."""

    def __init__(self, path):
        self.path = path + ".lock"
        self.fh = None

    def __enter__(self):
        _LOCK.acquire()
        try:
            import fcntl
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self.fh = open(self.path, "a")
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        except ImportError:        # non-POSIX: in-process lock only
            self.fh = None
        except Exception:
            _LOCK.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.fh is not None:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                self.fh.close()
        finally:
            self.fh = None
            _LOCK.release()
        return False


class BookError(Exception):
    """A refusal the AI should read and act on (not a crash)."""


def now_ist():
    return datetime.datetime.now(IST)


# ---------------------------------------------------------------- persistence

def load(path=None):
    path = path or BOOK_PATH
    if not os.path.exists(path):
        return {"positions": [], "orders": [], "previews": {}, "journal": [], "shadow": []}
    with open(path, encoding="utf-8") as fh:
        b = json.load(fh)
    for k, v in (("positions", []), ("orders", []), ("previews", {}), ("journal", []), ("shadow", [])):
        b.setdefault(k, v)
    return b


def save(book, path=None):
    path = path or BOOK_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(book, fh, indent=1, default=str)
    os.replace(tmp, path)


class Book(object):
    """One paper account with two pools. `provider` and `clock` are injectable for tests."""

    def __init__(self, path=None, provider=None, cfg=None, clock=None, options_runner=None, instruments_path=None):
        self.path = path or BOOK_PATH
        self.instruments_path = instruments_path      # None = the default instrument master
        self._provider = provider
        self.cfg = cfg if cfg is not None else size.load_config(None, market="IN")
        self.clock = clock or now_ist
        self.options_runner = options_runner or run_options_worker

    # ------------------------------------------------------------ helpers
    @property
    def provider(self):
        if self._provider is None:
            import data_in
            self._provider = data_in.get_provider()
        return self._provider

    def cap(self, pool):
        if pool not in POOLS:
            raise BookError("pool must be 'trading' or 'investing', not %r" % pool)
        v = float(self.cfg.get("budget") or 0)
        if v <= 0:
            raise BookError("config has no positive 'budget' for the pool cap")
        return v

    def pool_cfg(self, pool):
        """The config one pool trades under: the trading pool runs at TRADING_MIN_RR net reward:risk."""
        if pool == "trading":
            return dict(self.cfg, min_reward_risk=TRADING_MIN_RR)
        return self.cfg

    def open_positions(self, book, pool=None):
        return [p for p in book["positions"] if p["status"] == "OPEN" and (pool is None or p["pool"] == pool)]

    def committed(self, book, pool):
        return sum(float(p["capital_inr"]) for p in self.open_positions(book, pool))

    def room(self, book, pool):
        return max(0.0, self.cap(pool) - self.committed(book, pool))

    def sizing_room(self, book, pool):
        """Cash a new trade may use: the pool's free capital, or (capital.ENFORCE off, testing stage)
        the whole pool cap, so open positions never refuse or shrink a new one. room() still reports
        the real free capital."""
        return self.room(book, pool) if capital.enforced(pool) else self.cap(pool)

    def pool_state(self, book, pool):
        """trader-risk's broker-state view of ONE pool (its own daily loss / trades limits)."""
        return {"orders": [o for o in book["orders"] if o.get("pool") == pool]}

    def quote(self, symbol):
        q = self.provider.get_quote(symbol)
        px = q.get("price") or q.get("last_price")
        if px is None or float(px) <= 0:
            raise BookError("no price for %s from %s" % (symbol, q.get("provider") or "the provider"))
        return float(px), q.get("data_status") or q.get("tier") or "UNKNOWN"

    def journal(self, book, event, **kw):
        book["journal"].append(dict(kw, event=event, at=self.clock().strftime("%Y-%m-%d %H:%M:%S")))

    # ------------------------------------------------------------ equity
    def nifty_trend(self):
        """NIFTY's intraday state from completed 5m bars: {up, close, open, ema20, at}. Raises BookError
        (fail closed) when today's bars are missing."""
        now = self.clock()
        today, now_hm = now.date().isoformat(), now.strftime("%H:%M")
        d = self.provider.get_intraday_data("NIFTY", interval="5m", range_str="5d")
        bars = []
        for b in d.get("bars") or []:
            if b.get("c") is None or not b.get("date") or not b.get("start"):
                continue
            h, m = map(int, b["start"].split(":"))
            end = "%02d:%02d" % divmod(h * 60 + m + 5, 60)
            if b["date"] < today or (b["date"] == today and end <= now_hm):   # completed bars only
                bars.append(b)
        todays = [b for b in bars if b["date"] == today]
        if not todays:
            raise BookError("NIFTY_FILTER: no completed NIFTY 5m bar today yet -- can't confirm NIFTY is up")
        k, ema = 2.0 / (NIFTY_EMA + 1), None
        for b in bars:
            c = float(b["c"])
            ema = c if ema is None else c * k + ema * (1 - k)
        close, open_ = float(todays[-1]["c"]), float(todays[0].get("o") or todays[0]["c"])
        return {"up": close > open_ and close > ema, "close": close, "open": open_, "ema20": round(ema, 2),
                "at": todays[-1]["start"]}

    def preview_equity(self, pool, symbol, stop, target, entry=None, setup="ai_discretionary", source="ai",
                       max_capital=None, max_hold_days=None):
        """Size + risk-check a long equity trade. Returns the sized order, the trader-risk verdict and,
        on PASS, a preview_id to place within PREVIEW_TTL_MIN minutes. Nothing is recorded as a trade.
        source: "ai" (the MCP tools) or "rule" (scripts/momentum_basket.py). max_capital caps the cash
        handed to sizing (a basket slot); max_hold_days overrides the positional time stop."""
        style = POOLS.get(pool)
        if style is None:
            raise BookError("pool must be 'trading' (intraday) or 'investing' (multi-day)")
        if pool == "trading" and not TRADING_EQUITY_ENABLED:
            raise BookError("TRADING_POOL_PAUSED: intraday stock longs are paused (council review 2026-12-01: "
                            "negative open->close drift, no variant positive after charges). Record the idea "
                            "with shadow_trade instead -- it is scored like a real trade.")
        if pool == "investing" and source == "ai" and not INVESTING_AI_ENABLED:
            raise BookError("INVESTING_RULES_ONLY: the investing pool is run by the momentum basket rules "
                            "(scripts/momentum_basket.py). Record a multi-day idea with shadow_trade "
                            "(pool 'investing') instead.")
        sym = str(symbol).strip().upper()
        price, tier = self.quote(sym)
        asked = float(entry) if entry is not None else None
        # A paper fill happens at the live price, so an asked entry BELOW it (an alert's older trigger price)
        # is not reachable: size and risk-check at the live price. Sizing at the stale lower price understated
        # the risk, and trader-risk then blocked it with a confusing cost-estimate mismatch.
        entry = price if asked is None else max(asked, price)
        stop, target = float(stop), float(target)
        if pool == "trading" and NIFTY_UP_REQUIRED:
            nt = self.nifty_trend()
            if not nt["up"]:
                raise BookError("NIFTY_FILTER: trading-pool longs need NIFTY up; at %s NIFTY %.2f vs open %.2f, "
                                "EMA20 %.2f" % (nt["at"], nt["close"], nt["open"], nt["ema20"]))
        if not stop < entry < target:
            raise BookError("long only: need stop < entry < target (got stop %.2f, entry %.2f, target %.2f)"
                            % (stop, entry, target))
        with _BookLock(self.path):
            book = load(self.path)
            room = self.sizing_room(book, pool)
            if room <= 0:
                raise BookError("CAPITAL_CAP: the %s pool's Rs %.0f is fully committed" % (pool, self.cap(pool)))
            if max_capital is not None:
                # max_capital = the position's own capital; trader-budget still keeps its cash buffer
                # (cash_buffer_pct of the pool) out of the cash it is handed, so add it back.
                buf = float(self.cfg.get("cash_buffer_pct") or 0) / 100.0 * self.cap(pool)
                room = min(room, float(max_capital) + buf)
            now = self.clock()
            plan = {"symbol": sym, "side": "buy", "setup": setup, "entry": entry, "stop": stop, "target": target,
                    "asset_type": "EQUITY", "trading_style": style, "market": "IN", "exchange": "NSE",
                    "currency": "INR", "provider": "ai_book", "data_status": tier,
                    "flat_by": "positional" if style == "positional" else "15:20"}
            try:
                s = size.size_trade(plan, self.pool_cfg(pool), cash=room, today=now.date(), market="IN",
                                    trading_style=style, exchange="NSE", instruments_path=self.instruments_path)
            except Exception as e:
                raise BookError("BUDGET: %s" % str(e).strip().splitlines()[-1])
            if s.get("refusal") or not s.get("qty"):
                raise BookError("BUDGET: %s" % (s.get("refusal") or "qty 0 within Rs %.0f free" % room))
            order = size.build_order(s, self.pool_cfg(pool))
            order["trading_style"] = style
            positions = [{"symbol": p["symbol"], "qty": p["qty"]} for p in self.open_positions(book, pool)
                         if p["kind"] == "equity"]
            now_utc = now.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            res = risk.check([order], self.pool_cfg(pool), portfolio={"cash": room, "positions": positions},
                             prices={sym: price}, state=self.pool_state(book, pool), now=now_utc,
                             price_times={sym: now_utc}, market="IN", instruments_path=self.instruments_path)
            r = res["results"][0]
            out = {"verdict": r["verdict"], "reasons": r["reasons"], "warnings": r["warnings"] + res["warnings"],
                   "pool": pool, "style": style, "symbol": sym, "qty": s["qty"], "entry": s["entry"],
                   "stop": s["stop"], "target": s["target"], "capital_inr": round(s["qty"] * s["entry"], 2),
                   "max_loss_inr": s.get("net_risk_including_costs"), "net_reward_risk": s.get("net_reward_risk"),
                   "est_charges_inr": (s.get("transaction_costs") or {}).get("total"),
                   "last_price": price, "data_status": tier, "pool_free_inr": round(self.room(book, pool), 2),
                   "capital_cap_enforced": capital.enforced(pool)}
            if asked is not None and entry > asked:
                out["warnings"].append("asked entry %.2f is below the live price %.2f; sized and risk-checked at "
                                       "the live price (where a fill would happen)" % (asked, price))
            if r["verdict"] == "PASS":
                pid = "EQ-" + hashlib.sha256(("%s|%s" % (r["fingerprint"], now.isoformat())).encode()).hexdigest()[:10]
                book["previews"][pid] = dict(out, kind="equity", fingerprint=r["fingerprint"], order=order,
                                             source=source, setup=setup, sizing_cash=room,
                                             max_hold_days=int(max_hold_days) if max_hold_days else None,
                                             expires=(now + datetime.timedelta(minutes=PREVIEW_TTL_MIN)).isoformat())
                out["preview_id"] = pid
                save(book, self.path)
            return out

    # ------------------------------------------------------------ options (buy side, validated only)
    def preview_options(self, underlying, budget=None):
        """Run the trader-options specialist on one index/F&O stock and return its BUY_CE/BUY_PE signals.
        Only SIGNAL VALIDATED + actionable buys get a preview_id; the rest come back with their
        rejection reasons for the AI to read. Spreads/sells are never placeable here."""
        if not TRADING_OPTIONS_ENABLED:
            raise BookError("TRADING_POOL_PAUSED: option buys are paused (council review 2026-12-01: a Rs 2,000 "
                            "stop on one NIFTY lot is ~0.2% of the index, inside 5m noise; weekly buys/debit spreads "
                            "lose on real prices). Option trades will be re-tested on the recorded chains.")
        budget = float(budget or self.cfg.get("max_loss_per_trade_inr") or 2000.0)
        sigs = self.options_runner(str(underlying).strip().upper(), budget, TRADING_MIN_RR)
        out = []
        with _BookLock(self.path):
            book = load(self.path)
            now = self.clock()
            room = self.sizing_room(book, "trading")
            for s in sigs:
                strat = str(s.get("strategy") or "")
                ps = s.get("position_sizing") or {}
                row = {"strategy": strat, "contract": s.get("contract"), "underlying": s.get("underlying_instrument"),
                       "expiry": s.get("expiry"), "strike": s.get("strike"), "option_type": s.get("option_type"),
                       "premium": s.get("current_premium"), "stop": s.get("stop_loss"), "target": s.get("target_2"),
                       "target_1": s.get("target_1"), "lots": ps.get("lots"), "qty": ps.get("total_quantity"),
                       "capital_inr": s.get("capital_margin_requirement"), "max_loss_inr": s.get("maximum_loss"),
                       "net_reward_risk": s.get("expected_risk_reward_after_charges"),
                       "signal_state": s.get("signal_state"),
                       "reasons": [str(x)[:200] for x in (s.get("rejection_reasons") or [])][:6]}
                ok = bool(s.get("_validated")) and strat in ("BUY_CE", "BUY_PE")
                if ok and None in (row["premium"], row["stop"], row["target"], row["qty"], row["capital_inr"],
                                   row["max_loss_inr"]):
                    ok = False
                    row["reasons"].append("INCOMPLETE_SIGNAL: missing premium/stop/target/qty/capital")
                if ok and float(row["capital_inr"]) > room + 1e-6:
                    ok = False
                    row["reasons"].append("CAPITAL_CAP: needs Rs %.0f, trading pool has Rs %.0f free"
                                          % (float(row["capital_inr"]), room))
                if ok:
                    pid = "OP-" + hashlib.sha256(("%s|%s|%s" % (row["contract"], strat, now.isoformat())).encode()
                                                 ).hexdigest()[:10]
                    book["previews"][pid] = dict(row, kind="option", pool="trading", verdict="PASS",
                                                 expires=(now + datetime.timedelta(minutes=PREVIEW_TTL_MIN)).isoformat())
                    row["preview_id"] = pid
                    row["verdict"] = "PASS"
                else:
                    row["verdict"] = "BLOCK"
                out.append(row)
            save(book, self.path)
        return out

    def _option_limits(self, book, pv, today):
        """trader-risk's daily loss and trades/day limits applied to an option buy in the trading pool."""
        reasons = []
        recs = [o for o in self.pool_state(book, "trading")["orders"]
                if o.get("kind") == "entry" and o.get("date") == today]
        daily = float(self.cfg.get("max_daily_loss_inr") or 0)
        used = sum(float(o.get("max_loss") or 0) for o in recs)
        if daily and used + float(pv["max_loss_inr"]) > daily + 0.01:
            reasons.append("daily loss: Rs %.0f already at risk today + Rs %.0f > Rs %.0f limit"
                           % (used, float(pv["max_loss_inr"]), daily))
        cap_t = int(self.cfg.get("max_trades_per_day") or 0)
        if cap_t and len(recs) >= cap_t:
            reasons.append("trades: %d entries today, limit %d" % (len(recs), cap_t))
        per = float(self.cfg.get("max_loss_per_trade_inr") or 0)
        if per and float(pv["max_loss_inr"]) > per + 0.01:
            reasons.append("loss: Rs %.0f over the Rs %.0f per-trade limit" % (float(pv["max_loss_inr"]), per))
        cutoff = risk.hhmm(self.cfg.get("no_entries_after") or "15:00", "no_entries_after")
        if self.clock().time() > cutoff:
            reasons.append("window: after the %s no-new-entries cutoff" % cutoff.strftime("%H:%M"))
        return reasons

    # ------------------------------------------------------------ place / close
    def place(self, preview_id, rationale):
        """Paper-fill a PASSing preview at the live price (+1 tick). `rationale` is required: it is the
        AI's reason, kept in the journal next to the outcome so the AI's judgement can be scored."""
        if not rationale or len(str(rationale).strip()) < 10:
            raise BookError("rationale required: say in a sentence or two why you are taking this trade")
        with _BookLock(self.path):
            book = load(self.path)
            pv = book["previews"].get(preview_id)
            if pv is None:
                raise BookError("unknown preview_id %r (preview again)" % preview_id)
            now = self.clock()
            if now > datetime.datetime.fromisoformat(pv["expires"]):
                del book["previews"][preview_id]
                save(book, self.path)
                raise BookError("preview %s expired; prices move -- preview again" % preview_id)
            today = now.date().isoformat()
            if pv["kind"] == "equity":
                pos = self._fill_equity(book, pv, now)
            else:
                if not TRADING_OPTIONS_ENABLED:
                    raise BookError("TRADING_POOL_PAUSED: option buys are paused (council review 2026-12-01)")
                reasons = self._option_limits(book, pv, today)
                if reasons:
                    raise BookError("BLOCK: " + "; ".join(reasons))
                pos = self._fill_option(pv)
            pos.update(id="%s-%s-%d" % (today, pos["symbol"], len(book["positions"]) + 1), status="OPEN",
                       opened_at=now.strftime("%Y-%m-%d %H:%M:%S"), rationale=str(rationale).strip(),
                       preview_id=preview_id)
            book["positions"].append(pos)
            book["orders"].append({"pool": pos["pool"], "status": "placed", "kind": "entry", "side": "buy",
                                   "symbol": pos["symbol"], "qty": pos["qty"], "date": today,
                                   "at": now.isoformat(), "max_loss": pos["max_loss_inr"], "position_id": pos["id"]})
            del book["previews"][preview_id]
            self.journal(book, "OPEN", position_id=pos["id"], symbol=pos["symbol"], pool=pos["pool"],
                         entry=pos["entry"], stop=pos["stop"], target=pos["target"], qty=pos["qty"],
                         rationale=pos["rationale"], source=pos.get("source") or "ai")
            save(book, self.path)
            return pos

    def _fill_option(self, pv):
        """Option buy fill at the LIVE ask (+1 tick), not the preview's premium (which can be 10 min old):
        refused if it ran > MAX_DRIFT_R past the preview or if the loss to the premium stop now exceeds
        the per-trade limit (council review 2026-12-01)."""
        leg = {"underlying": pv["underlying"], "expiry": pv["expiry"], "strike": pv["strike"],
               "option_type": pv["option_type"], "symbol": pv["contract"]}
        fill = round(self.option_price(leg, side="ask") + TICK, 2)
        prem, stop, qty = float(pv["premium"]), float(pv["stop"]), int(pv["qty"])
        r = prem - stop
        if fill <= stop:
            raise BookError("premium %.2f is already at/below the stop %.2f -- the setup failed" % (fill, stop))
        if r > 0 and fill > prem + MAX_DRIFT_R * r:
            raise BookError("premium %.2f ran %.2fR past the previewed %.2f -- chasing; preview again"
                            % (fill, (fill - prem) / r, prem))
        per = float(self.cfg.get("max_loss_per_trade_inr") or 0)
        if per and qty * (fill - stop) > per + 0.01:
            raise BookError("at %.2f the loss to the stop would be Rs %.0f, over the Rs %.0f per-trade limit"
                            % (fill, qty * (fill - stop), per))
        return {"kind": "option", "pool": "trading", "style": "intraday", "symbol": pv["contract"],
                "underlying": pv["underlying"], "expiry": pv["expiry"], "strike": pv["strike"],
                "option_type": pv["option_type"], "strategy": pv["strategy"], "qty": qty,
                "entry": fill, "stop": stop, "target": float(pv["target"]),
                "capital_inr": round(fill * qty, 2),
                # the specialist's max loss includes charges; a worse live fill can only raise it
                "max_loss_inr": round(max(float(pv["max_loss_inr"]), qty * (fill - stop)), 2)}

    def _fill_equity(self, book, pv, now):
        if pv["pool"] == "trading" and not TRADING_EQUITY_ENABLED:
            raise BookError("TRADING_POOL_PAUSED: intraday stock longs are paused (council review 2026-12-01)")
        if pv["pool"] == "trading" and NIFTY_UP_REQUIRED:
            nt = self.nifty_trend()           # re-checked at the fill, not just at the preview (up to 10 min old)
            if not nt["up"]:
                raise BookError("NIFTY_FILTER at fill: at %s NIFTY %.2f vs open %.2f, EMA20 %.2f"
                                % (nt["at"], nt["close"], nt["open"], nt["ema20"]))
        price, tier = self.quote(pv["symbol"])
        fill = round(price + TICK, 2)
        r = float(pv["entry"]) - float(pv["stop"])
        if fill <= float(pv["stop"]):
            raise BookError("price %.2f is already at/below the stop %.2f -- the setup failed" % (price, pv["stop"]))
        if fill > float(pv["entry"]) + MAX_DRIFT_R * r:
            raise BookError("price %.2f ran %.2fR past the previewed entry %.2f -- chasing; preview again"
                            % (price, (fill - float(pv["entry"])) / r, pv["entry"]))
        # The fill can't add risk beyond the per-trade limit (the drift guard above keeps it small).
        per = float(self.cfg.get("max_loss_per_trade_inr") or 0)
        if per and int(pv["qty"]) * (fill - float(pv["stop"])) > per + 0.01:
            raise BookError("at %.2f the loss to the stop would be Rs %.0f, over the Rs %.0f per-trade limit; preview again"
                            % (fill, int(pv["qty"]) * (fill - float(pv["stop"])), per))
        # Re-run trader-risk on the exact previewed order at its previewed price (the order's charge
        # estimate is tied to it): daily loss / trades / window / capital must STILL pass now -- other
        # trades may have been placed since the preview.
        pool = pv["pool"]
        positions = [{"symbol": p["symbol"], "qty": p["qty"]} for p in self.open_positions(book, pool)
                     if p["kind"] == "equity"]
        now_utc = now.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        cash = self.sizing_room(book, pool)
        if pv.get("sizing_cash") is not None:
            cash = min(cash, float(pv["sizing_cash"]))
        res = risk.check([pv["order"]], self.pool_cfg(pool), portfolio={"cash": cash, "positions": positions},
                         prices={pv["symbol"]: float(pv["entry"])}, state=self.pool_state(book, pool), now=now_utc,
                         price_times={pv["symbol"]: now_utc}, market="IN", instruments_path=self.instruments_path)
        r0 = res["results"][0]
        if r0["verdict"] != "PASS":
            raise BookError("BLOCK at fill: " + "; ".join(r0["reasons"]))
        if r0["fingerprint"] != pv["fingerprint"]:
            raise BookError("order fingerprint changed since the preview (limits or config changed); preview again")
        qty = int(pv["qty"])
        pos = {"kind": "equity", "pool": pool, "style": pv["style"], "symbol": pv["symbol"], "qty": qty,
               "entry": fill, "stop": float(pv["stop"]), "target": float(pv["target"]),
               "capital_inr": round(fill * qty, 2), "max_loss_inr": pv["max_loss_inr"], "data_status": tier,
               "source": pv.get("source") or "ai", "setup": pv.get("setup")}
        if pv.get("max_hold_days"):
            pos["max_hold_days"] = int(pv["max_hold_days"])
        return pos

    def _charges(self, pos, exit_px, day):
        asset = "OPTIONS" if pos["kind"] == "option" else "EQUITY"
        c = size.calculate_indian_transaction_charges(asset, "buy", float(pos["entry"]), float(exit_px), int(pos["qty"]),
                                                      pos["style"], day)
        return float(c.get("total") if isinstance(c, dict) else (c or 0))

    def _close(self, book, pos, exit_px, reason, now):
        day = now.date().isoformat()
        gross = (float(exit_px) - float(pos["entry"])) * int(pos["qty"])
        net = gross - self._charges(pos, exit_px, day)
        risk_inr = (float(pos["entry"]) - float(pos["stop"])) * int(pos["qty"])
        pos.update(status="CLOSED", exit=round(float(exit_px), 2), exit_reason=reason,
                   closed_at=now.strftime("%Y-%m-%d %H:%M:%S"), gross_inr=round(gross, 2), net_inr=round(net, 2),
                   R=round(gross / risk_inr, 2) if risk_inr > 0 else None)
        if reason == "STOP" and float(exit_px) < float(pos["stop"]) - TICK - 1e-9:
            pos["gap_through"] = True          # realised loss beyond the planned stop (gap / sparse marks)
        book["orders"].append({"pool": pos["pool"], "status": "filled", "kind": "exit", "side": "sell",
                               "symbol": pos["symbol"], "qty": pos["qty"], "date": day, "at": now.isoformat(),
                               "pnl": round(net, 2), "position_id": pos["id"]})
        self.journal(book, "CLOSE", position_id=pos["id"], symbol=pos["symbol"], pool=pos["pool"], reason=reason,
                     exit=pos["exit"], net_inr=pos["net_inr"], R=pos["R"], source=pos.get("source") or "ai")
        return pos

    def option_price(self, pos, side="bid"):
        """Live price of one option leg from the chain: side "bid" (to sell / mark) or "ask" (to buy)."""
        ch = self.provider.get_option_chain(pos["underlying"], expiry=pos["expiry"])
        ch = ch.to_dict() if hasattr(ch, "to_dict") else ch
        for s in ch.get("strikes") or []:
            if abs(float(s.get("strike") or 0) - float(pos["strike"])) < 1e-6:
                leg = s.get(str(pos["option_type"]).lower()) or {}
                px = leg.get(side) or leg.get("last_price")
                if px:
                    return float(px)
        raise BookError("no chain price for %s" % pos["symbol"])

    def close(self, position_id, reason):
        """Close an open position at the live price (-1 tick). `reason` is required (journal)."""
        if not reason or len(str(reason).strip()) < 5:
            raise BookError("reason required for a discretionary exit")
        with _BookLock(self.path):
            book = load(self.path)
            pos = next((p for p in self.open_positions(book) if p["id"] == position_id), None)
            if pos is None:
                raise BookError("no open position %r" % position_id)
            px = self.option_price(pos) if pos["kind"] == "option" else self.quote(pos["symbol"])[0]
            out = self._close(book, pos, max(TICK, round(px - TICK, 2)), "AI: " + str(reason).strip(), self.clock())
            save(book, self.path)
            return out

    # ------------------------------------------------------------ deterministic exits
    def mark(self):
        """Walk every open position: stop / target from bars after the fill (stop checked first), intraday
        flat by 15:20 at the 15:15 bar's close, positional stops on today's 5m bars (GTT-like) and a time
        stop after max_hold_days. Also walks open SHADOW trades with the same rules. Runs without the AI --
        exits are rules, not opinions. Returns the positions it closed plus marks for the rest."""
        closed, marks, shadow_closed = [], [], []
        with _BookLock(self.path):
            book = load(self.path)
            now = self.clock()
            for pos in self.open_positions(book):
                try:
                    hit = self._walk(pos, now)
                except Exception as e:
                    marks.append({"id": pos["id"], "symbol": pos["symbol"], "error": str(e)[:160]})
                    continue
                if hit:
                    closed.append(self._close(book, pos, hit[0], hit[1], now))
                else:
                    marks.append({"id": pos["id"], "symbol": pos["symbol"], "last": pos.get("last"),
                                  "open_R": pos.get("open_R")})
            for sh in [x for x in book["shadow"] if x.get("status") == "OPEN"]:
                try:
                    hit = self._walk(sh, now)
                except Exception:
                    continue                  # a shadow mark error just waits for the next mark
                if hit:
                    shadow_closed.append(self._close_shadow(book, sh, hit[0], hit[1], now))
            save(book, self.path)
        return {"closed": closed, "open": marks, "shadow_closed": shadow_closed}

    @staticmethod
    def _ceil5(dt):
        """'HH:MM' of the first 5m bar that starts at/after `dt` (the fill's own bar holds pre-fill prices)."""
        mins = dt.hour * 60 + dt.minute
        if dt.second or mins % 5:
            mins = (mins // 5 + 1) * 5
        return "%02d:%02d" % divmod(mins, 60)

    def _walk(self, pos, now):
        stop, target, entry = float(pos["stop"]), float(pos["target"]), float(pos["entry"])
        opened = datetime.datetime.strptime(pos["opened_at"], "%Y-%m-%d %H:%M:%S")
        today = now.date().isoformat()
        oday = opened.date().isoformat()
        held = None
        if pos["kind"] == "option":
            px = self.option_price(pos)
            bars = [{"l": px, "h": px, "c": px, "o": px}]
        elif pos["style"] == "intraday":
            d = self.provider.get_intraday_data(pos["symbol"], interval="5m",
                                                range_str="1d" if today == oday else "5d")
            first = self._ceil5(opened)
            # bars after the fill's own bar, up to the 15:15 bar: a 15:20+ print (closing auction) is past flat-by
            bars = [b for b in (d.get("bars") or []) if b.get("date") == oday and first <= b.get("start", "") < "15:20"]
        else:
            age = (now.date() - opened.date()).days
            d = self.provider.get_historical_data(pos["symbol"], range_str="3mo" if age < 80 else "2y", interval="1d")
            daily = [b for b in (d.get("bars") or []) if oday < b.get("date", "") < today]
            intra = []
            if today >= oday:
                try:
                    di = self.provider.get_intraday_data(pos["symbol"], interval="5m", range_str="1d")
                    first = self._ceil5(opened) if today == oday else "00:00"
                    intra = [b for b in (di.get("bars") or []) if b.get("date") == today and b.get("start", "") >= first]
                except Exception:
                    intra = []
                if not intra and today > oday:      # no 5m bars: fall back to today's daily bar
                    intra = [b for b in (d.get("bars") or []) if b.get("date") == today]
            bars = daily + intra
            held = len(daily) + (1 if (intra and today > oday) else 0)
        for b in bars:
            if b.get("l") is not None and float(b["l"]) <= stop:
                o = b.get("o")
                return (min(stop, float(o)) if o is not None else stop) - TICK, "STOP"
            if b.get("h") is not None and float(b["h"]) >= target:
                return target - TICK, "TARGET"
        last = float(bars[-1]["c"]) if bars else None
        if last is not None:
            pos["last"] = last
            pos["open_R"] = round((last - entry) / (entry - stop), 2) if entry > stop else None
        if pos["style"] == "intraday" and (now.date() > opened.date() or now.time() >= FLAT_BY):
            if last is None:
                raise BookError("flat-by due but no price for %s" % pos["symbol"])
            return last - TICK, "FLAT_BY"
        if pos["style"] == "positional" and last is not None and held is not None:
            if held >= int(pos.get("max_hold_days") or MAX_HOLD_DAYS):
                return last - TICK, "TIME"
        return None

    # ------------------------------------------------------------ shadow decisions (scored, never filled)
    def shadow_trade(self, pool, symbol, stop, target, p_win, rationale, base_rate=None):
        """Record what the AI WOULD trade, at the live price + 1 tick, without capital or a fill. Walked by
        mark() with the real exit rules and scored at a hypothetical Rs-2,000-risk size after charges, so
        the AI's judgement (and its p_win calibration) is measured while live trading is paused."""
        style = POOLS.get(pool)
        if style is None:
            raise BookError("pool must be 'trading' or 'investing'")
        if not rationale or len(str(rationale).strip()) < 10:
            raise BookError("rationale required: why this trade, and what makes it better than the average alert")
        try:
            p = float(p_win)
        except (TypeError, ValueError):
            raise BookError("p_win required: your probability (0-1) that this trade ends with a net profit")
        if not 0.0 < p < 1.0:
            raise BookError("p_win must be strictly between 0 and 1")
        now = self.clock()
        cutoff = risk.hhmm(self.cfg.get("no_entries_after") or "15:00", "no_entries_after")
        if not (datetime.time(9, 15) <= now.time() <= cutoff):
            raise BookError("shadow trades follow the real window: 09:15 to %s IST" % cutoff.strftime("%H:%M"))
        sym = str(symbol).strip().upper()
        price, tier = self.quote(sym)
        entry, stop, target = round(price + TICK, 2), float(stop), float(target)
        if not stop < entry < target:
            raise BookError("long only: need stop < entry < target (entry would be %.2f)" % entry)
        per = float(self.cfg.get("max_loss_per_trade_inr") or 2000.0)
        cap = float(self.cfg.get("max_order_inr") or self.cfg.get("budget") or 100000.0)
        qty = max(1, min(int(per // (entry - stop)), int(cap // entry)))
        with _BookLock(self.path):
            book = load(self.path)
            today = now.date().isoformat()
            n_today = sum(1 for x in book["shadow"] if x["pool"] == pool and x["opened_at"][:10] == today)
            limit = int(self.cfg.get("max_trades_per_day") or 3)
            if n_today >= limit:
                raise BookError("shadow trades follow the real %d entries/day limit per pool" % limit)
            row = {"id": "SH-%s-%s-%d" % (today, sym, len(book["shadow"]) + 1), "kind": "equity", "pool": pool,
                   "style": style, "symbol": sym, "qty": qty, "entry": entry, "stop": stop, "target": target,
                   "p_win": round(p, 3), "base_rate": base_rate, "rationale": str(rationale).strip(),
                   "data_status": tier, "status": "OPEN", "opened_at": now.strftime("%Y-%m-%d %H:%M:%S")}
            book["shadow"].append(row)
            self.journal(book, "SHADOW_OPEN", position_id=row["id"], symbol=sym, pool=pool, entry=entry, stop=stop,
                         target=target, p_win=row["p_win"], rationale=row["rationale"])
            save(book, self.path)
            return row

    def _close_shadow(self, book, sh, exit_px, reason, now):
        day = now.date().isoformat()
        gross = (float(exit_px) - float(sh["entry"])) * int(sh["qty"])
        chg = SHADOW_CHARGE_INR if SHADOW_CHARGE_INR is not None else self._charges(sh, exit_px, day)
        risk_inr = (float(sh["entry"]) - float(sh["stop"])) * int(sh["qty"])
        net = gross - chg
        sh.update(status="CLOSED", exit=round(float(exit_px), 2), exit_reason=reason,
                  closed_at=now.strftime("%Y-%m-%d %H:%M:%S"), gross_inr=round(gross, 2), net_inr=round(net, 2),
                  R=round(gross / risk_inr, 2) if risk_inr > 0 else None,
                  net_R=round(net / risk_inr, 2) if risk_inr > 0 else None)
        self.journal(book, "SHADOW_CLOSE", position_id=sh["id"], symbol=sh["symbol"], pool=sh["pool"], reason=reason,
                     exit=sh["exit"], net_inr=sh["net_inr"], R=sh["R"], p_win=sh.get("p_win"))
        return sh

    def shadow_stats(self, pool=None):
        """The AI's shadow record: net R and Rs after charges, hit rate, and whether its p_win beats the base
        rate (Brier score; lower is better). Skill = positive net R AND brier < brier_base over >= 100 trades."""
        rows = [x for x in load(self.path).get("shadow", []) if pool is None or x["pool"] == pool]
        done = [x for x in rows if x.get("status") == "CLOSED"]
        out = {"open": sum(1 for x in rows if x.get("status") == "OPEN"), "closed": len(done),
               "needed_for_verdict": 100}
        if not done:
            return out
        ys = [1.0 if x["net_inr"] > 0 else 0.0 for x in done]
        ps = [float(x.get("p_win") or 0.5) for x in done]
        base = sum(ys) / len(ys)
        out.update(wins=int(sum(ys)), hit_rate=round(base, 3),
                   avg_p_win=round(sum(ps) / len(ps), 3),
                   net_inr=round(sum(x["net_inr"] for x in done), 2),
                   avg_net_R=round(sum(float(x.get("net_R") or 0) for x in done) / len(done), 3),
                   brier=round(sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ys), 4),
                   brier_base=round(sum((base - y) ** 2 for y in ys) / len(ys), 4),
                   by_exit={k: sum(1 for x in done if x["exit_reason"] == k) for k in sorted(set(x["exit_reason"] for x in done))})
        return out

    def journal_stats(self, pool=None):
        """Real (filled) record per pool: trades, wins, net Rs, avg R, charges paid."""
        book = load(self.path)
        out = {}
        for pl in ([pool] if pool else list(POOLS)):
            done = [p for p in book["positions"] if p["pool"] == pl and p["status"] == "CLOSED"]
            out[pl] = {"trades": len(done), "wins": sum(1 for p in done if p["net_inr"] > 0),
                       "net_inr": round(sum(p["net_inr"] for p in done), 2),
                       "charges_inr": round(sum(p["gross_inr"] - p["net_inr"] for p in done), 2),
                       "avg_R": round(sum(float(p.get("R") or 0) for p in done) / len(done), 2) if done else None}
        return out

    # ------------------------------------------------------------ views
    def summary(self):
        book = load(self.path)
        today = self.clock().date().isoformat()
        out = {"paper_only": True, "pools": {}}
        for pool in POOLS:
            closed = [p for p in book["positions"] if p["pool"] == pool and p["status"] == "CLOSED"]
            today_net = sum(p["net_inr"] for p in closed if str(p.get("closed_at", ""))[:10] == today)
            entries_today = [o for o in book["orders"] if o.get("pool") == pool and o.get("kind") == "entry"
                             and o.get("date") == today]
            out["pools"][pool] = {
                "cap_inr": self.cap(pool), "committed_inr": round(self.committed(book, pool), 2),
                "free_inr": round(self.room(book, pool), 2),
                "realized_net_inr": round(sum(p["net_inr"] for p in closed), 2),
                "today_net_inr": round(today_net, 2), "entries_today": len(entries_today),
                "risk_at_stops_today_inr": round(sum(float(o.get("max_loss") or 0) for o in entries_today), 2),
                "trades_closed": len(closed), "wins": sum(1 for p in closed if p["net_inr"] > 0),
                "min_net_reward_risk": self.pool_cfg(pool).get("min_reward_risk"),
                "open": self.open_positions(book, pool)}
        out["limits"] = {k: self.cfg.get(k) for k in ("max_loss_per_trade_inr", "max_daily_loss_inr",
                                                       "max_trades_per_day", "min_reward_risk", "no_entries_after")}
        return out

    def journal_tail(self, n=20):
        return load(self.path)["journal"][-int(n):]


def run_options_worker(sym, budget, min_rr=None):
    """The trader-options specialist in its own subprocess with a hard timeout (same isolation as
    scripts/market_watch.py). Returns its signal list, each flagged `_validated`."""
    cmd = [sys.executable, os.path.join(BASE_DIR, "scripts", "market_watch.py"), "--options-worker", sym,
           "--budget", str(budget)] + (["--min-rr", str(min_rr)] if min_rr is not None else [])
    out = subprocess.run(cmd, cwd=BASE_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         universal_newlines=True, timeout=120)
    if out.returncode != 0:
        raise BookError("options analysis failed: %s" % (out.stderr.strip().splitlines() or ["exit %d" % out.returncode])[-1])
    return json.loads(out.stdout[out.stdout.index("["):])
