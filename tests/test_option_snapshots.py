"""scripts/option_snapshots.py: compact chain records and session slot timing. Hermetic."""
import datetime
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _load import load  # noqa: E402

snaps = load("scripts", "option_snapshots")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def chain(n=60, atm=25600.0):
    rows = []
    for i in range(n):
        k = atm + 50 * (i - n // 2)
        leg = {"bid": 10.0, "ask": 10.5, "last_price": 10.2, "volume": 100, "open_interest": 1000, "iv": 15.0,
               "greeks": {"delta": 0.5}, "symbol": "X", "instrument_key": "NSE_FO|1"}
        rows.append({"strike": k, "ce": dict(leg), "pe": dict(leg)})
    return {"underlying": "NIFTY", "underlying_price": atm + 7, "expiry": "2026-12-01", "atm_strike": atm,
            "pcr": 0.9, "data_status": "CURRENT", "strikes": rows}


class FakeProvider(object):
    def get_option_chain(self, sym):
        if sym == "BANKNIFTY":
            raise RuntimeError("Upstox returned empty option chain")
        return chain()


class TestSnapshots(unittest.TestCase):
    def test_compact_keeps_strikes_around_atm_and_research_fields(self):
        rec = snaps.compact(chain(), "2026-12-01 10:00:20", each_side=5)
        ks = [r["k"] for r in rec["strikes"]]
        self.assertEqual(len(ks), 11)
        self.assertEqual(ks[5], 25600.0)
        leg = rec["strikes"][0]["ce"]
        self.assertEqual(set(leg), set(snaps.LEG_KEYS) | {"delta"})       # no symbols/keys bloat
        self.assertEqual((rec["spot"], rec["expiry"], rec["data_status"]), (25607.0, "2026-12-01", "CURRENT"))

    def test_one_underlying_failing_does_not_stop_the_other(self):
        d = tempfile.mkdtemp()
        at = datetime.datetime(2026, 12, 1, 10, 0, 20, tzinfo=IST)
        w, errs = snaps.snapshot(FakeProvider(), at=at, out_dir=d)
        self.assertEqual(w, 1)
        self.assertTrue(errs and errs[0].startswith("BANKNIFTY"))
        lines = open(os.path.join(d, "2026-12-01.jsonl")).read().splitlines()
        self.assertEqual(json.loads(lines[0])["underlying"], "NIFTY")

    def test_next_slot_inside_the_session(self):
        t = lambda h, m, s=0: datetime.datetime(2026, 12, 1, h, m, s, tzinfo=IST)
        self.assertEqual(snaps.next_slot(t(8, 30)), t(9, 15, 20))         # before the open -> first slot
        self.assertEqual(snaps.next_slot(t(10, 2)), t(10, 5, 20))
        self.assertEqual(snaps.next_slot(t(10, 5, 30)), t(10, 10, 20))
        self.assertEqual(snaps.next_slot(t(15, 27)), t(15, 30, 20))       # the closing snapshot
        self.assertIsNone(snaps.next_slot(t(15, 31)))


if __name__ == "__main__":
    unittest.main()
