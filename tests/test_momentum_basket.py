"""scripts/momentum_basket.py: the investing pool's rules-based momentum basket (council review 2026-12-01).
Hermetic: synthetic daily bars, the AI paper book with a fake provider and a fixed clock."""
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _load import load  # noqa: E402

mb = load("scripts", "momentum_basket")
import test_ai_book as tb  # noqa: E402  (FakeProvider, Clock, CFG, instrument master)

book_mod = tb.book_mod


def series(growth, n=300, start=100.0, vol=1000.0):
    """n daily bars growing by `growth` per bar."""
    d0 = datetime.date(2025, 1, 1)
    return [{"date": (d0 + datetime.timedelta(days=i)).isoformat(), "o": start * (1 + growth) ** i,
             "h": start * (1 + growth) ** i, "l": start * (1 + growth) ** i, "c": start * (1 + growth) ** i, "v": vol}
            for i in range(n)]


class TestRules(unittest.TestCase):
    def test_momentum_skips_the_last_month(self):
        bars = series(0.001)
        m = mb.momentum(bars)
        self.assertAlmostEqual(m, (1.001 ** (mb.LOOKBACK - 1 - mb.SKIP)) - 1, places=9)
        self.assertIsNone(mb.momentum(bars[:100]))

    def test_universe_needs_history_and_ranks_by_traded_value(self):
        daily = {"BIG": series(0.0, vol=1e6), "SMALL": series(0.0, vol=10), "NEW": series(0.0, n=100, vol=1e9)}
        self.assertEqual(mb.universe(daily, n=1), ["BIG"])
        self.assertNotIn("NEW", mb.universe(daily, n=5))

    def test_rank_and_buffered_rebalance(self):
        daily = {"S%02d" % i: series(0.0001 * i) for i in range(30)}
        ranked = mb.rank(daily)
        self.assertEqual(ranked[0][0], "S29")
        held = ["S29", "S15", "S02"]                      # S15 ranks 15th (inside 20): kept; S02 sold
        sell, buy = mb.plan_rebalance(ranked, held)
        self.assertEqual(sell, ["S02"])
        self.assertEqual(len(buy), mb.TOP_N - 2)
        self.assertNotIn("S29", buy)
        self.assertEqual(buy[0], "S28")

    def test_roll_chains_benchmark_value(self):
        b = mb.roll(None, {"A": 100.0}, ["A"])
        self.assertEqual((b["value"], b["refs"]), (1.0, {"A": 100.0}))
        b = mb.roll(b, {"A": 110.0, "B": 50.0}, ["B"])
        self.assertAlmostEqual(b["value"], 1.1)
        self.assertEqual(b["refs"], {"B": 50.0})


class TestBasket(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.flags = {f: getattr(book_mod, f) for f in tb.FLAGS}
        for f in tb.FLAGS:                       # the real (paused) settings: the basket must work under them
            setattr(book_mod, f, False)
        self.addCleanup(lambda: [setattr(book_mod, f, v) for f, v in self.flags.items()])
        inst, _, _ = tb.tick_t._write_inr_cache(d)
        self.p = tb.FakeProvider()
        self.clock = tb.Clock("09:31")
        self.bk = book_mod.Book(path=os.path.join(d, "book.json"), provider=self.p, cfg=dict(tb.CFG),
                                clock=self.clock, instruments_path=inst)
        # 25 names that all trade at the fake provider's price; RELIANCE/TCS/INFY... must be in the instrument
        # master, so reuse its symbols for the top of the ranking.
        names = ["RELIANCE", "TCS", "INFY", "SBIN", "MRF"] + ["X%02d" % i for i in range(20)]
        self.daily = {s: series(0.002 - 0.0001 * i) for i, s in enumerate(names)}
        self.logs = []
        self.basket = mb.Basket(book=self.bk, state_path=os.path.join(d, "basket.json"),
                                fetch=lambda syms: {s: self.daily[s] for s in syms if s in self.daily},
                                universe_syms=names, clock=self.clock, log=self.logs.append)

    def test_first_run_rebalances_and_buys_within_the_daily_limits(self):
        self.assertTrue(self.basket.run_once())
        st = mb.load_state(self.basket.state_path)
        self.assertEqual(st["month"], "2026-10")
        held = self.basket.held()
        self.assertGreaterEqual(len(held), 1)
        self.assertLessEqual(len(held), 3)                         # trader-risk: 3 entries/day per pool
        for p in held:
            self.assertEqual((p["pool"], p["source"], p["setup"], p["max_hold_days"]),
                             ("investing", "rule", "mom12_1", mb.MAX_HOLD_DAYS))
            self.assertLessEqual(p["capital_inr"], mb.SLOT_INR)
            self.assertAlmostEqual(p["stop"], p["entry"] * (1 - mb.STOP_PCT), delta=p["entry"] * 0.002)
        self.assertEqual(len(st["queue"]) + len(held) + sum("skip" in x for x in self.logs), mb.TOP_N)
        self.assertFalse(self.basket.run_once())                    # once a day
        self.assertIn("Momentum basket", self.basket.report())

    def test_outside_the_window_does_nothing(self):
        self.clock.set("09:20")
        self.assertFalse(self.basket.run_once())

    def test_too_few_ranked_names_refuses_to_rebalance(self):
        self.basket.universe_syms = ["RELIANCE", "TCS"]
        with self.assertRaises(RuntimeError):
            self.basket.run_once()


if __name__ == "__main__":
    unittest.main()
