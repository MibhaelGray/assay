"""Unit tests for execution hardening, shrinkage beta-neutral hedging, strict review exits, and Summary Card parsing."""

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import pandas as pd

from factor_rotation import journal
from factor_rotation.config import NY
from factor_rotation.paper import book, daily, entries, proposals, replay, rules, spreads
from test_paper_book import DAY, Broker, Case, fill
from test_three_pass import MORNING, Pass, candidate, verdict


class SpreadCapTests(unittest.TestCase):
    def test_regular_spread_limit_scales_with_atr_and_clamps(self):
        self.assertEqual(rules.regular_spread_limit(None), 0.005)
        self.assertEqual(rules.regular_spread_limit(0.0), 0.005)
        self.assertEqual(rules.regular_spread_limit(0.02), 0.005)     # 0.20 * 2% = 0.4% -> floor 0.5%
        self.assertEqual(rules.regular_spread_limit(0.035), 0.007)    # 0.20 * 3.5% = 0.7%
        self.assertEqual(rules.regular_spread_limit(0.06), 0.010)     # 0.20 * 6% = 1.2% -> cap 1.0%

    def test_venue_spread_limits_preserve_overnight_and_extended(self):
        self.assertEqual(entries.spread_limit("overnight", 0.08), 0.005)
        self.assertEqual(entries.spread_limit("extended", 0.02), 0.02)
        self.assertEqual(entries.spread_limit("regular", 0.04), 0.008)

    def test_spreads_verdict_uses_atr_scaled_regular_limit_when_flagged(self):
        doc = {
            "session": DAY.isoformat(),
            "passes": {
                "morning": {
                    "at_pass": {
                        "venue": "regular",
                        "limit": 0.005,
                        "atr_scaled": True,
                        "gateway_ok": True,
                        "books": {"AAA": [99.65, 100.35], "HHH": [99.95, 100.05]},  # 0.70% spread on AAA
                        "missing": {},
                    }
                }
            },
        }
        base = {"pass": "morning", "long": ["AAA"], "short": ["HHH"]}
        hi_atr = {**base, "signal": {"numbers": {"atr_pct": 0.04}}}   # cap 0.80% -> tradeable
        lo_atr = {**base, "signal": {"numbers": {"atr_pct": 0.02}}}   # cap 0.50% -> not tradeable
        self.assertTrue(spreads.verdict(hi_atr, doc)["tradeable"])
        self.assertFalse(spreads.verdict(lo_atr, doc)["tradeable"])


class BetaNeutralHedgingTests(unittest.TestCase):
    def test_hedge_ratio_shrinks_and_clamps(self):
        self.assertEqual(rules.hedge_ratio(None), 1.0)
        self.assertEqual(rules.hedge_ratio(1.0), 1.0)
        self.assertEqual(rules.hedge_ratio(2.0), 1.6)                 # 0.7*2 + 0.3 = 1.7 -> clamp 1.6
        self.assertEqual(rules.hedge_ratio(0.2), 0.5)                 # 0.7*0.2 + 0.3 = 0.44 -> clamp 0.5
        self.assertEqual(rules.hedge_ratio(1.5), 1.35)                # 0.7*1.5 + 0.3 = 1.35

    def test_size_legs_scales_only_hedge_leg(self):
        legs = rules.size_legs(["AAA"], ["XLF"], {"AAA": 100.0, "XLF": 50.0}, 10_000, hedge="XLF", hedge_ratio=1.35)
        by_sym = {l["symbol"]: l for l in legs}
        self.assertEqual(by_sym["AAA"]["shares"], 100)                # $10,000 core
        self.assertEqual(by_sym["XLF"]["shares"], 270)                # $13,500 hedge (1.35x)

    def test_weights_and_filled_notional_stay_consistent_with_beta_hedge(self):
        w_long = journal._weights({"long": ["AAA"], "short": ["XLF"], "hedge": "XLF", "hedge_ratio": 1.35})
        self.assertEqual(w_long, {"AAA": 1.0, "XLF": -1.35})
        w_short = journal._weights({"long": ["XLF"], "short": ["AAA"], "hedge": "XLF", "hedge_ratio": 1.35})
        self.assertEqual(w_short, {"XLF": 1.35, "AAA": -1.0})

        trade = {
            "notional": 10_000,
            "hedge": "XLF",
            "hedge_ratio": 1.35,
            "legs": [
                {"symbol": "AAA", "side": "long", "shares": 100, "ref_price": 100.0},
                {"symbol": "XLF", "side": "short", "shares": 270, "ref_price": 50.0},
            ],
        }
        partial_held = [
            {"symbol": "AAA", "side": "long", "shares": 50, "entry_price": 100.0},
            {"symbol": "XLF", "side": "short", "shares": 135, "entry_price": 50.0},
        ]
        # Core-side partial notional is $5,000, NOT the $6,750 hedge side.
        self.assertEqual(rules.filled_notional(trade, partial_held), 5_000.0)


class ProposalBetaAndReviewTests(Pass):
    def test_short_proposal_uses_stock_beta_to_hedge_not_inverted(self):
        # Short stock AAA with high beta (1.8) against sector ETF XLF: hedge_ratio must be 0.7*1.8+0.3 = 1.56
        # (never inverted to cov(XLF, AAA)/var(AAA)).
        c_short = {
            **candidate("AAA", hedge="XLF", direction="short"),
            "hedge_fit": {"corr_60d": 0.75, "beta_60d": 1.8},
        }
        path = daily.screens.live_path(DAY, "morning")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "as_of": "2026-11-06", "session": DAY.isoformat(), "slot": "morning", "live": True,
            "phase": "regular", "prices_at": "2026-11-09T10:55:00-05:00", "candidates": [c_short], "in_book": [],
        }))
        self.prices["XLF"] = 50.0
        _, doc, _ = self.record("morning", MORNING, verdict("AAA", 1))
        p = doc["proposals"][0]
        self.assertEqual(p["long"], ["XLF"])
        self.assertEqual(p["short"], ["AAA"])
        self.assertEqual(p["hedge_ratio"], 1.56)

        trades, _ = rules.proposal_trades([p], DAY.isoformat(), {"AAA": 50.0, "XLF": 50.0}, set(), capital=1_000_000)
        t = trades[0]
        self.assertEqual(t["hedge_ratio"], 1.56)
        by_sym = {l["symbol"]: l for l in t["legs"]}
        self.assertAlmostEqual(by_sym["XLF"]["shares"] / by_sym["AAA"]["shares"], 1.56, places=2)

    def test_high_atr_trade_enters_inside_scaled_regular_spread(self):
        # 4% ATR -> regular spread cap = 0.80%. Spread of 0.70% fills for 4% ATR, stands down for 2% ATR.
        c_hi = {**candidate("AAA", hedge=None), "numbers": {"price": 50.0, "atr_pct": 0.04}}
        c_lo = {**candidate("BBB", hedge=None), "numbers": {"price": 20.0, "atr_pct": 0.02}}
        path = daily.screens.live_path(DAY, "morning")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "as_of": "2026-11-06", "session": DAY.isoformat(), "slot": "morning", "live": True,
            "phase": "regular", "prices_at": "2026-11-09T10:55:00-05:00", "candidates": [c_hi, c_lo], "in_book": [],
        }))
        self.record("morning", MORNING, verdict("AAA", 1, hedge=None), verdict("BBB", 2, hedge=None))
        # Both quoted at 0.70% spread
        books = {"AAA": (49.825, 50.175), "BBB": (19.93, 20.07), "SPY": (499.95, 500.05)}
        b = Broker()
        r = self.enter(MORNING, b, books=books)
        self.assertIn("AAA", {o["symbol"] for o in r["orders"]})
        self.assertNotIn("BBB", {o["symbol"] for o in r["orders"]})

    def test_open_trade_review_exit_requires_broken_and_primary_source(self):
        self.write("entries", date(2026, 11, 6), {"trades": [{
            "id": "T1", "book": "dynamic", "source": "test", "name": "AAA", "setup": "breakout", "direction": "long",
            "why": "", "entry_date": "2026-11-06", "horizon_days": 4, "stop": {"spread_pct": -5.0},
            "notional": 2500, "hedge": "HHH",
            "legs": [{"symbol": "AAA", "side": "long", "shares": 25, "ref_price": 100.0},
                     {"symbol": "HHH", "side": "short", "shares": 25, "ref_price": 100.0}],
        }]})
        self.write("fills", date(2026, 11, 6), {"fills": [fill("T1", "AAA", "BOT", 25), fill("T1", "HHH", "SLD", 25)]})
        self.screen("morning")

        with self.assertRaisesRegex(ValueError, "thesis='broken'"):
            self.record("morning", MORNING, reviews=[
                {"trade_id": "T1", "action": "exit", "thesis": "played_out", "reason": "up enough"}
            ])
        with self.assertRaisesRegex(ValueError, "primary_source"):
            self.record("morning", MORNING, reviews=[
                {"trade_id": "T1", "action": "exit", "thesis": "broken", "reason": "looked weak"}
            ])
        _, _, _ = self.record("morning", MORNING, reviews=[
            {"trade_id": "T1", "action": "exit", "thesis": "broken",
             "primary_source": "SEC Form 8-K 9:00 AM CT: guidance cut 15%",
             "reason": "Management cut FY guidance in 8-K."}
        ])
        rev = proposals.reviews(DAY)["T1"]
        self.assertEqual(rev["primary_source"], "SEC Form 8-K 9:00 AM CT: guidance cut 15%")


class SummaryCardExtractionTests(unittest.TestCase):
    def test_extracts_summary_card_losslessly_and_omits_full_notes(self):
        card_body = (
            "- **Catalyst & numbers:** Revenue beat by 8% ($1.42B vs $1.31B); FY27 guide raised +6%.\n"
            "- **Priced-in vs. surprise:** Stock only up 4% vs 9% implied move; street models stale.\n"
            "- **Dated events (1–10 sessions):** Investor Day in 3 sessions (Dec 10).\n"
            "- **Strongest case against:** Gross margin guided -40 bp QoQ on cloud mix; crowded long.\n"
            "- **Source quality:** Primary SEC 8-K Ex. 99.1 + company IR release."
        )
        full_notes = "\n## Full Research Notes\n" + ("Detailed paragraph with lots of extra context. " * 200)
        report = f"## Summary Card\n{card_body}\n{full_notes}"
        out = replay.extract_judge_report(report, limit=2400)
        self.assertIn("Strongest case against", out)
        self.assertIn("Gross margin guided -40 bp", out)
        self.assertNotIn("Full Research Notes", out)
        self.assertNotIn("trimmed at", out)

    def test_falls_back_to_trim_on_legacy_reports_without_summary_card(self):
        legacy = "Legacy narrative report without structured card. " * 100
        out = replay.extract_judge_report(legacy, limit=200)
        self.assertIn("trimmed at 200 chars", out)
        self.assertTrue(out.startswith("Legacy narrative"))


if __name__ == "__main__":
    unittest.main()
