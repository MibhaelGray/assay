"""The as-planned book (learn.as_planned): which takes are in it, the planned entry, and its running total.
No network, no gateway.

    uv run python -m unittest discover -s tests
"""

import unittest
from unittest import mock

import pandas as pd

from factor_rotation.paper import learn

TAKE = {"id": "2026-11-18-P01", "session": "2026-11-18", "pass": "night", "decision": "take",
        "long": ["AAA"], "short": ["HHH"], "plan": {"horizon_days": 3, "stop": {"spread_pct": -5.0}}}
TRADE = {"id": "2026-11-18-S01", "proposal_id": TAKE["id"], "notional": 20000,
         "legs": [{"symbol": "AAA", "side": "long", "shares": 100}, {"symbol": "HHH", "side": "short", "shares": 50}]}
PLAN = {"status": "time", "bps": 300.0, "path": [["2026-11-18", 100.0], ["2026-11-19", 300.0]]}


def order(symbol, action, ref):
    return {"trade_id": TRADE["id"], "symbol": symbol, "action": action, "ref_price": ref}


def doc(*runs):
    return {"trades": [TRADE], "runs": list(runs)}


class WhichTakesAreInTheBook(unittest.TestCase):
    def test_a_pass_is_not_in_it(self):
        self.assertEqual(learn.as_planned({**TAKE, "decision": "pass"}, PLAN, None, None, doc(), pd.DataFrame()), {})

    def test_a_take_a_rule_kept_out_is_not_in_it_and_keeps_its_size(self):
        for why in ("spread_liquidity", "cap_skipped", "other"):
            got = learn.as_planned(TAKE, PLAN, "unfilled", why, doc(), pd.DataFrame())
            self.assertEqual(got, {"notional_planned": 20000.0, "as_planned": False}, why)

    def test_a_take_the_gateway_lost_is_in_it_at_the_pass_marks(self):
        got = learn.as_planned(TAKE, PLAN, "unfilled", "gateway_fault", doc(), pd.DataFrame())
        self.assertTrue(got["as_planned"])
        self.assertEqual((got["as_planned_entry"], got["as_planned_bps"], got["as_planned_usd"]), ("pass", 300.0, 600.0))
        self.assertTrue(got["as_planned_done"])

    def test_a_filled_take_that_went_straight_in_uses_the_pass_marks(self):
        run = {"at": "2026-11-17T20:45:00-05:00", "orders": [order("AAA", "BUY", 50.0), order("HHH", "SELL", 80.0)]}
        got = learn.as_planned(TAKE, PLAN, "filled", None, doc(run), pd.DataFrame())
        self.assertEqual((got["as_planned_entry"], got["as_planned_usd"]), ("pass", 600.0))


class ThePlannedEntryAfterASpreadWait(unittest.TestCase):
    QUEUED = {"at": "2026-11-17T20:45:00-05:00", "orders": [], "deferred": [TRADE["id"]]}
    OPEN = {"at": "2026-11-18T09:35:00-05:00", "orders": [order("AAA", "BUY", 51.0), order("AAA", "BUY", 51.2)]}
    HEDGE = {"at": "2026-11-18T09:37:00-05:00", "orders": [order("HHH", "SELL", 79.0), order("AAA", "SELL", 55.0)]}

    def test_it_is_the_first_entry_order_of_each_leg(self):
        run, prices = learn._spread_wait(TRADE, doc(self.QUEUED, self.OPEN, self.HEDGE))
        self.assertEqual(run["at"], self.OPEN["at"])
        self.assertEqual(prices, {"AAA": 51.0, "HHH": 79.0})   # the later AAA sell is an exit, not an entry

    def test_a_retry_warning_counts_as_waiting_on_the_spread(self):
        tried = {"at": "2026-11-18T09:35:00-05:00", "orders": [],
                 "warnings": [f"{TRADE['id']} AAA: spread wider than 0.5% (AAA 0.8%) (try 1 of 3), so the whole trade waits."]}
        later = {"at": "2026-11-18T09:37:00-05:00", "orders": [order("AAA", "BUY", 51.0)]}
        self.assertIsNotNone(learn._spread_wait(TRADE, doc(tried, later)))

    def test_a_wait_on_the_gateway_is_not_a_spread_wait(self):
        fault = {"at": "2026-11-17T20:45:00-05:00", "orders": [],
                 "warnings": [f"{TRADE['id']} AAA: no quote for AAA from the gateway, so the whole trade waits for the next try."]}
        self.assertIsNone(learn._spread_wait(TRADE, doc(fault, self.OPEN)))
        self.assertIsNone(learn._spread_wait(TRADE, doc({**self.QUEUED, "dry_run": True}, self.OPEN)))

    def test_a_waited_take_is_marked_again_from_those_quotes(self):
        again = {"status": "open", "bps": -50.0, "path": [["2026-11-18", -50.0]]}
        with mock.patch.object(learn, "_mark_outcome", return_value=again) as marked, \
             mock.patch("factor_rotation.paper.entries.marks", return_value={"at": "x", "prices": {"AAA": 50.0, "HHH": 80.0, "SPY": 600.0}}):
            got = learn.as_planned(TAKE, PLAN, "filled", None, doc(self.QUEUED, self.OPEN, self.HEDGE), pd.DataFrame())
        kw = marked.call_args.kwargs
        self.assertEqual(kw["marks"], {"at": self.OPEN["at"], "prices": {"AAA": 51.0, "HHH": 79.0, "SPY": 600.0}})
        self.assertEqual(kw["anchor"].isoformat(), "2026-11-18")
        self.assertEqual((got["as_planned_entry"], got["as_planned_bps"], got["as_planned_usd"]), ("spread", -50.0, -100.0))
        self.assertFalse(got["as_planned_done"])

    def test_a_leg_with_no_priced_order_falls_back_to_the_pass_marks(self):
        with mock.patch("factor_rotation.paper.entries.marks", return_value={"at": "x", "prices": {"AAA": 50.0, "HHH": 80.0, "SPY": 600.0}}):
            got = learn.as_planned(TAKE, PLAN, "filled", None, doc(self.QUEUED, self.OPEN), pd.DataFrame())
        self.assertEqual((got["as_planned_entry"], got["as_planned_bps"]), ("pass", 300.0))


class TheRunningTotal(unittest.TestCase):
    def test_each_take_is_carried_at_its_latest_result_and_held_after_it_ends(self):
        rows = [
            {"as_planned": True, "notional_planned": 10000, "as_planned_path": [["2026-11-18", 100.0], ["2026-11-19", -200.0]]},
            {"as_planned": True, "notional_planned": 20000, "as_planned_path": [["2026-11-19", 50.0], ["2026-11-20", 150.0]]},
            {"as_planned": False, "notional_planned": 30000, "as_planned_path": [["2026-11-18", 900.0]]},
            {"as_planned": True, "notional_planned": None, "as_planned_path": [["2026-11-18", 900.0]]},
        ]
        self.assertEqual(learn.as_planned_history(rows), [
            {"date": "2026-11-18", "trades": 1, "pnl": 100.0},
            {"date": "2026-11-19", "trades": 2, "pnl": -100.0},
            {"date": "2026-11-20", "trades": 2, "pnl": 100.0},
        ])


if __name__ == "__main__":
    unittest.main()
