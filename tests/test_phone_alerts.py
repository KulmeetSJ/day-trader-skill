"""scripts/phone_alerts.py: what reaches the phone, batching, NIFTY gate on leads, retry on failure.
Hermetic: fake book and sender, temp state; never calls osascript."""
import csv
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _load import load  # noqa: E402

pa = load("scripts", "phone_alerts")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
COLS = ["date", "kind", "symbol", "setup", "entry", "stop", "target", "qty", "risk_inr_incl_costs", "net_rr"]


class FakeBook(object):
    def __init__(self):
        self.journal = []
        self.up = True
        self.fail_nifty = False

    def journal_tail(self, n):
        return list(self.journal)

    def nifty_trend(self):
        if self.fail_nifty:
            raise RuntimeError("no NIFTY bars")
        return {"up": self.up, "close": 25100.0, "open": 25000.0, "ema20": 25050.0, "at": "10:00"}

    def summary(self):
        return {"pools": {"trading": {"today_net_inr": 1234.5, "entries_today": 2, "open": [],
                                      "realized_net_inr": -1053.4},
                          "investing": {"today_net_inr": 0, "entries_today": 0, "open": [1],
                                        "realized_net_inr": 0}}}


class TestPhoneAlerts(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sent = []
        self.fail = False

        def sender(cfg, text, priority):
            if self.fail:
                raise RuntimeError("Messages not signed in")
            self.sent.append((priority, text))
        self.bk = FakeBook()
        self.n = pa.Notifier(cfg={"imessage_to": "+919800000000"}, sender=sender,
                             seen_path=os.path.join(self.d, "seen.json"), state_dir=self.d)
        self.t = datetime.datetime(2026, 11, 30, 10, 0, tzinfo=IST)

    def leads(self, *syms):
        with open(os.path.join(self.d, "opportunities.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, COLS)
            w.writeheader()
            for s in syms:
                w.writerow({"date": "2026-11-30", "kind": "equity", "symbol": s, "setup": "vwap_reclaim",
                            "entry": 100, "stop": 98, "target": 104.4, "qty": 500, "risk_inr_incl_costs": 1050,
                            "net_rr": 2.05})

    def test_old_history_not_replayed_then_new_trade_and_exit_batched(self):
        self.bk.journal = [{"event": "CLOSE", "symbol": "OLD", "pool": "trading"}]
        self.assertIsNone(self.n.check(self.bk, self.t))
        self.bk.journal += [{"event": "OPEN", "symbol": "TCS", "pool": "trading", "qty": 10, "entry": 3000,
                             "stop": 2980, "target": 3030, "rationale": "Breakout with NIFTY firm."},
                            {"event": "CLOSE", "symbol": "TCS", "pool": "trading", "reason": "TARGET",
                             "exit": 3029.95, "net_inr": 250.0, "R": 1.5}]
        text = self.n.check(self.bk, self.t)
        self.assertEqual(len(self.sent), 1)                                  # one message for both
        self.assertEqual(self.sent[0][0], "high")                            # AI trades: high priority
        self.assertIn("AI BUY TCS", text)
        self.assertIn("AI EXIT TCS (trading) TARGET", text)
        self.assertNotIn("OLD", text)
        self.assertIsNone(self.n.check(self.bk, self.t))                     # nothing new

    def test_leads_not_sent_since_council_review(self):
        self.n.check(self.bk, self.t)
        self.leads("INFY")
        self.assertIsNone(self.n.check(self.bk, self.t))                     # SEND_LEADS off (2026-12-01)

    def test_shadow_and_basket_events_are_labelled(self):
        self.n.check(self.bk, self.t)
        self.bk.journal += [{"event": "SHADOW_OPEN", "symbol": "TCS", "pool": "trading", "entry": 1, "stop": 0.5,
                             "target": 2, "p_win": 0.4},
                            {"event": "OPEN", "source": "rule", "symbol": "INFY", "pool": "investing", "qty": 5,
                             "entry": 1500, "stop": 1275, "target": 2025, "rationale": "Momentum basket."}]
        text = self.n.check(self.bk, self.t)
        self.assertIn("AI SHADOW (not filled) TCS", text)
        self.assertIn("BASKET BUY INFY", text)

    def test_leads_only_while_nifty_up_and_fail_closed(self):
        self.addCleanup(setattr, pa, "SEND_LEADS", pa.SEND_LEADS)
        pa.SEND_LEADS = True
        self.n.check(self.bk, self.t)
        self.leads("INFY")
        self.bk.up = False
        self.assertIsNone(self.n.check(self.bk, self.t))
        self.leads("INFY", "WIPRO")
        self.bk.up, self.bk.fail_nifty = True, True
        self.assertIsNone(self.n.check(self.bk, self.t))
        self.bk.fail_nifty = False
        self.leads("INFY", "WIPRO", "HCLTECH")
        text = self.n.check(self.bk, self.t)
        self.assertIn("LEAD INFY", text)                                     # pending leads still go out
        self.assertIn("LEAD HCLTECH", text)
        self.assertEqual(self.sent[-1][0], "default")                        # leads only: default priority

    def test_failed_send_is_retried(self):
        self.n.check(self.bk, self.t)
        self.bk.journal.append({"event": "CLOSE", "symbol": "SBIN", "pool": "trading", "reason": "STOP",
                                "exit": 800, "net_inr": -1000, "R": -1.0})
        self.fail = True
        self.assertIsNone(self.n.check(self.bk, self.t))
        self.fail = False
        self.assertIn("AI EXIT SBIN", self.n.check(self.bk, self.t))

    def test_end_of_day_summary_once(self):
        self.n.check(self.bk, self.t)
        late = self.t.replace(hour=15, minute=36)
        text = self.n.check(self.bk, late)
        self.assertIn("END OF DAY", text)
        self.assertIn("trading: today Rs +1234", text)
        self.assertIsNone(self.n.check(self.bk, late))

    def test_disabled_without_config(self):
        n = pa.Notifier(cfg={}, sender=lambda *a: self.fail_test())
        self.assertFalse(n.enabled)
        self.assertIsNone(n.check(self.bk, self.t))

    def test_ntfy_request_and_send_all_partial_delivery(self):
        reqs = []

        class Resp(object):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        pa.send_ntfy("https://ntfy.sh/", "daytrader-abc", "AI BUY TCS", "high",
                     opener=lambda req, timeout: reqs.append(req) or Resp())
        r = reqs[0]
        self.assertEqual((r.full_url, r.get_method(), r.data), ("https://ntfy.sh/daytrader-abc", "POST", b"AI BUY TCS"))
        self.assertEqual(r.get_header("Priority"), "high")
        orig_n, orig_i = pa.send_ntfy, pa.send_imessage
        try:
            pa.send_ntfy = lambda *a, **k: None
            pa.send_imessage = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not signed in"))
            errs = pa.send_all({"ntfy_topic": "t", "imessage_to": "+91"}, "x")
            self.assertTrue(errs and errs[0].startswith("imessage"))           # delivered via ntfy anyway
            pa.send_ntfy = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
            with self.assertRaises(RuntimeError):
                pa.send_all({"ntfy_topic": "t", "imessage_to": "+91"}, "x")    # none delivered -> retry later
        finally:
            pa.send_ntfy, pa.send_imessage = orig_n, orig_i

    def test_text_goes_as_argv_not_into_the_script(self):
        calls = []

        class R(object):
            returncode = 0
            stderr = ""
        pa.send_imessage("+91 98", 'He said "hi" & quit', runner=lambda cmd, **kw: calls.append(cmd) or R())
        self.assertEqual(calls[0][-2:], ['He said "hi" & quit', "+91 98"])
        self.assertNotIn("hi", calls[0][2])


if __name__ == "__main__":
    unittest.main()
