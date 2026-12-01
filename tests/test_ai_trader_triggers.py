"""ai_trader wake-up rules (2026-11-20) and per-process Upstox pacing. Hermetic: temp state dir, fixed clock."""
import csv
import datetime
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import ai_trader  # noqa: E402
import upstox_speed  # noqa: E402

IST = ai_trader.IST
OPP = ["date", "time", "kind", "symbol", "setup", "entry", "stop", "target"]
REJ = ["date", "time", "kind", "symbol", "net_rr", "reasons"]


def at(h, m):
    return datetime.datetime(2026, 11, 23, h, m, tzinfo=IST)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.orig = ai_trader.STATE
        ai_trader.STATE = self.dir
        self.seen = {"date": "2026-11-23", "alerts": 0, "reviews": ["09:50"], "runs": 0, "last_run": None,
                     "managed": [], "nifty_side": None}

    def tearDown(self):
        ai_trader.STATE = self.orig
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, fields, rows):
        with open(os.path.join(self.dir, name), "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow(r)

    def rejected(self, n, rr, kind="equity", sym="ABC"):
        return [{"date": "2026-11-23", "time": "10:00", "kind": kind, "symbol": "%s%d" % (sym, i),
                 "net_rr": rr, "reasons": "BUDGET"} for i in range(n)]


class TestAlerts(Base):
    def alert(self, t="09:33", sym="ANGELONE"):
        return {"date": "2026-11-23", "time": t, "kind": "equity", "symbol": sym, "setup": "ema_alignment",
                "entry": "337.7", "stop": "331.0", "target": "352.45"}

    def test_alert_reason_names_the_call_and_defaults_to_no_trade(self):
        self.write("opportunities.csv", OPP, [self.alert("10:05")])
        r = ai_trader.pending_reasons(self.seen, at(10, 6))
        self.assertEqual(len(r), 1)
        self.assertIn("the default is no trade", r[0])
        self.assertIn("ANGELONE ema_alignment entry 337.7 stop 331.0 target 352.45", r[0])
        self.assertEqual(ai_trader.pending_reasons(self.seen, at(10, 8)), [])     # not repeated

    def test_opening_rush_is_batched_into_one_decision(self):
        self.seen["reviews"] = []
        self.write("opportunities.csv", OPP, [self.alert("09:31", "A"), self.alert("09:33", "B")])
        self.assertEqual(ai_trader.pending_reasons(self.seen, at(9, 35)), [])      # held until 09:50
        self.write("opportunities.csv", OPP, [self.alert("09:31", "A"), self.alert("09:33", "B"), self.alert("09:41", "C")])
        r = ai_trader.pending_reasons(self.seen, at(9, 50))
        self.assertTrue(r[0].startswith("3 new intraday alert(s)"), r)

    def test_prompt_is_shadow_mode_without_quotas(self):
        p = ai_trader.PROMPT
        self.assertIn("shadow_trade", p)
        self.assertIn("The DEFAULT is NO TRADE", p)
        self.assertNotIn("Rs 1,500-5,000", p)
        self.assertNotIn("Aim for 1-3", p)
        self.assertIn("{stats}", p)

    def test_refusals_spreads_and_scans_no_longer_wake(self):
        self.write("rejected.csv", REJ, self.rejected(5, "1.95"))
        self.write("options_calls.csv", ["time", "status"], [{"time": "2026-11-23 15:10", "status": "CALL"}])
        self.write("equity_calls.csv", ["scan_date"], [{"scan_date": "2026-11-23"}])
        self.assertEqual(ai_trader.pending_reasons(self.seen, at(10, 5)), [])

    def test_reviews_left(self):
        self.assertEqual(ai_trader.reviews_left(self.seen, at(10, 0)), 3)
        self.assertEqual(ai_trader.reviews_left(self.seen, at(15, 51)), 0)


class FakeBook(object):
    path = "unused"

    def __init__(self, positions, nifty=None):
        self.positions, self.nifty = positions, nifty

    def open_positions(self, book):
        return self.positions

    def nifty_trend(self):
        if self.nifty is None:
            raise RuntimeError("no bars")
        return self.nifty


class TestManage(Base):
    def setUp(self):
        Base.setUp(self)
        self.orig_load = ai_trader.book_mod.load
        ai_trader.book_mod.load = lambda path=None: {}

    def tearDown(self):
        ai_trader.book_mod.load = self.orig_load
        Base.tearDown(self)

    def test_position_at_half_r_wakes_once_per_side(self):
        bk = FakeBook([{"id": "p1", "pool": "investing", "symbol": "X", "open_R": -0.6}])
        r = ai_trader.manage_reasons(self.seen, at(11, 0), bk)
        self.assertEqual(len(r), 1)
        self.assertIn("-0.60R", r[0])
        self.assertEqual(ai_trader.manage_reasons(self.seen, at(11, 2), bk), [])
        bk.positions[0]["open_R"] = 0.55
        self.assertEqual(len(ai_trader.manage_reasons(self.seen, at(11, 30), bk)), 1)

    def test_rule_positions_never_wake_the_ai(self):
        bk = FakeBook([{"id": "b1", "pool": "investing", "symbol": "X", "open_R": -0.9, "source": "rule"}])
        self.assertEqual(ai_trader.manage_reasons(self.seen, at(11, 0), bk), [])

    def test_nifty_crossing_its_open_with_a_trading_position(self):
        pos = [{"id": "t1", "pool": "trading", "symbol": "X", "open_R": 0.1}]
        bk = FakeBook(pos, {"close": 25010.0, "open": 25000.0, "at": "10:00"})
        self.assertEqual(ai_trader.manage_reasons(self.seen, at(10, 5), bk), [])     # first look: no cross
        bk.nifty = {"close": 24990.0, "open": 25000.0, "at": "10:10"}
        r = ai_trader.manage_reasons(self.seen, at(10, 15), bk)
        self.assertTrue(r and r[0].startswith("NIFTY crossed below"), r)


class TestPacing(unittest.TestCase):
    def test_profiles_set_defaults_but_explicit_values_win(self):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "2026-11-20"))
            os.makedirs(os.path.join(d, "2026-11-23"))
            env = upstox_speed.apply("ai_mcp", {"UPSTOX_HIST_CACHE_DIR": d, "UPSTOX_MAX_RPS": "1"}, today="2026-11-23")
            self.assertEqual(env["UPSTOX_MAX_RPS"], "1")
            self.assertEqual(env["UPSTOX_BATCH_WORKERS"], "2")
            self.assertEqual(sorted(os.listdir(d)), ["2026-11-23"])            # old cache day dropped
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_shares_stay_under_the_burst(self):
        self.assertLessEqual(sum(float(p["UPSTOX_MAX_RPS"]) for p in upstox_speed.PROFILES.values()), 15)


if __name__ == "__main__":
    unittest.main()
