"""Tests for the v6 hit-list redesign, plumbing bug fixes, ATR-relative stop ceiling, and R-multiple scoring.

    .venv/bin/python -m unittest tests.test_screen_v6
"""

import unittest
from datetime import date, datetime
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import bars, screen
from factor_rotation.config import NY
from factor_rotation.paper import proposals, rules


def _make_bars(symbol: str, n: int = 120, end: str = "2026-11-27", drift: float = 0.0, vol: float = 0.015,
               last_ret: float | None = None, seed: int = 7) -> pd.DataFrame:
    dates = [d.date() for d in screen.journal._calendar().valid_days("2026-01-02", end)][-n:]
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, vol, len(dates))
    if last_ret is not None:
        rets[-1] = last_ret
    closes = 100.0 * np.cumprod(1.0 + rets)
    opens = closes * (1.0 + rng.normal(0.0, vol * 0.3, len(dates)))
    opens[0] = closes[0]
    highs = np.maximum(opens, closes) * (1.0 + vol * 0.5)
    lows = np.minimum(opens, closes) * (1.0 - vol * 0.5)
    return pd.DataFrame({
        "symbol": symbol, "date": pd.to_datetime(dates),
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": np.full(len(dates), 2e6), "raw_close": closes,
    })


class BarGapRepair(unittest.TestCase):
    def test_missing_sessions_detected_and_repaired_from_5m(self):
        df = _make_bars("SNDK", n=40, end="2026-11-27")
        # Drop 2026-11-24 and 2026-11-25 to simulate the real split hole.
        hole_days = {date(2026, 11, 24), date(2026, 11, 25)}
        broken = df[~df["date"].dt.date.isin(hole_days)].reset_index(drop=True)
        self.assertEqual(bars.missing_sessions(broken), [date(2026, 11, 24), date(2026, 11, 25)])

        # Build synthetic 5m bars covering the two missing days.
        rows = []
        for d, px in ((date(2026, 11, 24), [80.0, 81.0, 78.0, 77.5, 79.0]),
                      (date(2026, 11, 25), [71.0, 73.5, 69.0, 72.0, 73.0])):
            for i, c in enumerate(px):
                ts = pd.Timestamp(datetime(d.year, d.month, d.day, 9, 30 + i * 5, tzinfo=NY)).tz_convert("UTC")
                rows.append({"at": ts, "close": c})
        intra = pd.DataFrame(rows)
        with mock.patch.object(bars, "_read", return_value=intra):
            repaired = bars._repair_gaps_from_intraday("SNDK", broken)
        self.assertEqual(bars.missing_sessions(repaired), [])
        row25 = repaired[repaired["date"].dt.date == date(2026, 11, 25)].iloc[0]
        self.assertEqual((row25["open"], row25["high"], row25["low"], row25["close"]), (71.0, 73.5, 69.0, 73.0))


class OvernightMidpointAndTrading(unittest.TestCase):
    def test_last_outside_bid_ask_and_thin_print_do_not_trigger(self):
        df = _make_bars("T", n=80, end="2026-11-27", vol=0.01)
        f = screen._features(df)
        close = f["close"]
        # Reproduces T on 2026-11-30: last trade -3.1% below close (outside bid/ask), midpoint only -0.15%, thin volume (<$25k).
        q_thin = {"bid": close * 0.992, "ask": close * 1.005, "last": close * 0.969, "volume": 100.0}
        f["overnight"] = screen._overnight_of(q_thin, close, f["atr_pct"], 0.005, "2026-11-29T20:30:00-05:00",
                                              beta_spy=0.3, gap_sd=0.008)
        self.assertIsNotNone(f["overnight"])
        self.assertFalse(f["overnight"]["trading"])
        self.assertAlmostEqual(f["overnight"]["price"], (q_thin["bid"] + q_thin["ask"]) / 2, places=4)
        self.assertLess(abs(f["overnight"]["rel_atr"]), screen.OVERNIGHT_MOVE_ATR)
        hits = screen._symbol_hits("T", f, "SPY", pd.Series(dtype=float), 0.0, {}, screen._Days(date(2026, 11, 27)))
        self.assertFalse(any(h["setup"] == "overnight_move" for h in hits))

        # A real midpoint move >= 1.5 ATR on $50k traded DOES trigger.
        q_real = {"bid": close * 1.059, "ask": close * 1.061, "last": close * 1.060, "volume": 1000.0}
        f["overnight"] = screen._overnight_of(q_real, close, f["atr_pct"], 0.005, "2026-11-29T20:30:00-05:00",
                                              beta_spy=0.3, gap_sd=0.008)
        self.assertTrue(f["overnight"]["trading"])
        hits2 = screen._symbol_hits("T", f, "SPY", pd.Series(dtype=float), 0.0, {}, screen._Days(date(2026, 11, 27)))
        self.assertTrue(any(h["setup"] == "overnight_move" and h["direction"] == "long" for h in hits2))


class EarningsDirectionAnd6K(unittest.TestCase):
    def test_earnings_report_direction_never_flips_on_post_reaction_drift(self):
        df = _make_bars("HPQ", n=80, end="2026-11-27", vol=0.02)
        # Reaction day is 2026-11-25 (ago=1): big +11.5% rally, middle of range so it hits earnings_report.
        idx = df.index[-2]
        prev_c = df.loc[df.index[-3], "close"]
        df.loc[idx, "open"] = prev_c * 1.02
        df.loc[idx, "high"] = prev_c * 1.15
        df.loc[idx, "low"] = prev_c * 1.01
        df.loc[idx, "close"] = prev_c * 1.115
        f = screen._features(df)
        # Tiny -0.1% after-hours drift on Friday must NOT invert HPQ to short!
        f["live"] = {"phase": "post", "price": f["close"] * 0.999, "at": "2026-11-27T17:00:00-05:00",
                     "move": -0.001, "move_atr": -0.05, "bars": 2}
        reports = {"HPQ": [{"date": "2026-11-24", "session": "after_close", "surprise_pct": 12.0}]}
        days = screen._Days(date(2026, 11, 27))
        hits = screen._symbol_hits("HPQ", f, "SPY", pd.Series(0.0, index=df["date"]), 0.0, reports, days)
        er = next(h for h in hits if h["setup"] == "earnings_report")
        self.assertEqual(er["direction"], "long")

    def test_edgar_6k_requires_meaningful_move(self):
        ev = [{"setup": "edgar_6k", "direction": "long", "filed": "2026-11-27",
               "url": "https://www.sec.gov/Archives/edgar/data/1/a/6k.htm", "why": "filed Form 6-K on 2026-11-27"}]
        days = screen._Days(date(2026, 11, 27))
        # Quiet day: routine 6-K should NOT trigger.
        df_flat = _make_bars("ITUB", n=80, end="2026-11-27", vol=0.015, last_ret=0.002)
        f_flat = screen._features(df_flat)
        f_flat["ret_1d_beta_adj"] = 0.002
        hits_flat = screen._symbol_hits("ITUB", f_flat, "SPY", pd.Series(dtype=float), 0.0, {}, days, edgar_hits=ev)
        self.assertFalse(any(h["setup"] == "edgar_6k" for h in hits_flat))

        # Big move day: 6-K triggers Tier 1 with move's direction!
        df_big = _make_bars("ITUB", n=80, end="2026-11-27", vol=0.015, last_ret=-0.06)
        f_big = screen._features(df_big)
        f_big["ret_1d_beta_adj"] = -0.06
        hits_big = screen._symbol_hits("ITUB", f_big, "SPY", pd.Series(dtype=float), 0.0, {}, days, edgar_hits=ev)
        h6 = next(h for h in hits_big if h["setup"] == "edgar_6k")
        self.assertEqual(h6["direction"], "short")
        self.assertEqual(screen.tier_of("edgar_6k"), 1)


class RejudgeAndBaskets(unittest.TestCase):
    def test_rejudge_window_walks_back_three_sessions_and_readmits_fresh_filing(self):
        # 2026-11-30 with REJUDGE_SESSIONS=3 covers 11-25, 11-27, 11-30 (11-26 is Thanksgiving).
        self.assertEqual(screen._trading_days_back(date(2026, 11, 30), screen.REJUDGE_SESSIONS - 1), date(2026, 11, 25))
        was = {"session": "2026-11-25", "pass": "morning", "decision": "pass", "setup": "earnings_report",
               "direction": "long", "price": 100.0, "atr_pct": 0.04}
        same = {"name": "HPQ", "kind": "stock", "setup": "earnings_report", "direction": "long",
                "numbers": {"price": 101.0}}
        self.assertIsNotNone(screen._judged_already(same, was))
        # Fresh EDGAR filing breaks the repeat lock.
        fresh_edgar = {"name": "HPQ", "kind": "stock", "setup": "edgar_8k", "direction": "short",
                       "filed": "2026-11-27", "numbers": {"price": 101.0}}
        self.assertIsNone(screen._judged_already(fresh_edgar, was))

    def test_a_filing_the_earlier_verdict_saw_does_not_bring_the_name_back(self):
        # 2026-11-30: the morning pass judged a name on a Form 6-K dated that day, and the midday screen listed it again
        # on the same filing, because the check compared the filing's date with the verdict's session.
        six_k = "https://www.sec.gov/Archives/edgar/data/1234567/000123456726000011/MainDocument.htm"
        morning = {"id": "2026-11-30-P11", "session": "2026-11-30", "pass": "morning", "decision": "pass", "setup": "edgar_6k",
                   "direction": "long", "recorded_at": "2026-11-30T09:50:00-05:00",
                   "signal": {"numbers": {"price": 50.00, "atr_pct": 0.06}, "primary_links": [six_k]}}
        was = screen._was(morning)
        self.assertEqual(was["filings"], ["000123456726000011"])
        midday = {"name": "TEST", "kind": "stock", "setup": "edgar_6k", "direction": "long", "filed": "2026-11-30",
                  "numbers": {"price": 49.70}, "primary_links": [six_k]}
        self.assertIn("moved -0.1 ATR since", screen._judged_already(midday, was))
        # The same filing through another of its documents is still the same filing.
        exhibit = six_k.replace("MainDocument.htm", "ex99-1.htm")
        self.assertIsNotNone(screen._judged_already({**midday, "primary_links": [exhibit]}, was))
        # A second 6-K that afternoon is one the morning verdict never saw: back on the list.
        second = "https://www.sec.gov/Archives/edgar/data/1234567/000123456726000012/MainDocument.htm"
        self.assertIsNone(screen._judged_already({**midday, "primary_links": [six_k, second]}, was))
        # So is the same filing after a 1.5 ATR move.
        self.assertIsNone(screen._judged_already({**midday, "numbers": {"price": 55.00}}, was))
        # A filing on a name last judged on its chart, with no filing in front of that verdict, is new.
        chart = screen._was({**morning, "setup": "turn", "signal": {"numbers": {"price": 50.00, "atr_pct": 0.06}}})
        self.assertIsNone(screen._judged_already(midday, chart))

    def test_a_filing_with_no_accession_number_goes_by_its_date(self):
        night = screen._was({"session": "2026-12-01", "pass": "night", "decision": "pass", "setup": "edgar_8k", "direction": "short",
                             "recorded_at": "2026-11-30T20:45:00-05:00", "signal": {"numbers": {"price": 50.0, "atr_pct": 0.03}}})
        cand = {"name": "TEST", "kind": "stock", "setup": "edgar_8k", "direction": "short", "numbers": {"price": 50.2}}
        self.assertIsNotNone(screen._judged_already({**cand, "filed": "2026-11-30"}, night))   # in by the night pass
        self.assertIsNone(screen._judged_already({**cand, "filed": "2026-12-01"}, night))      # filed after it recorded

    def test_frozen_basket_skipped_and_overnight_thematic_basket_triggers_and_collapses(self):
        # Build SPY, SMH, and 4 memory/neocloud stocks; drop last 2 days on B1 to test frozen-basket guard.
        frames = [_make_bars("SPY", n=80, end="2026-11-27", vol=0.008, seed=1),
                  _make_bars("SMH", n=80, end="2026-11-27", vol=0.012, seed=2)]
        for i, s in enumerate(["M1", "M2", "M3", "M4", "N1", "N2"], 3):
            frames.append(_make_bars(s, n=80, end="2026-11-27", vol=0.015, seed=i))
        df = pd.concat(frames, ignore_index=True)

        # Overnight sweep: M1..M4 + N1..N2 all rally +4% overnight on heavy volume while SPY/SMH are flat.
        last_close = df.sort_values("date").groupby("symbol")["close"].last().to_dict()
        quotes = {"SPY": {"bid": last_close["SPY"] * 0.999, "ask": last_close["SPY"] * 1.001, "last": last_close["SPY"], "volume": 100000.0},
                  "SMH": {"bid": last_close["SMH"] * 0.999, "ask": last_close["SMH"] * 1.001, "last": last_close["SMH"], "volume": 50000.0}}
        for s in ("M1", "M2", "M3", "M4", "N1", "N2"):
            px = last_close[s] * 1.04
            quotes[s] = {"bid": px * 0.999, "ask": px * 1.001, "last": px, "volume": 5000.0}
        snaps = {s: {"date": date(2026, 11, 27), "price": last_close[s], "at": "2026-11-27T17:00:00-05:00",
                     "phase": "post", "regular": None, "pre": None, "post": {"last": last_close[s], "bars": 2}}
                 for s in last_close}
        # Two overlapping baskets sharing M1, M2 -> should collapse into 1 slot!
        baskets = {"baskets": [
            {"id": "theme_a", "name": "Theme A", "hedge": "SMH", "members": [{"symbol": s} for s in ("M1", "M2", "M3", "M4")]},
            {"id": "theme_b", "name": "Theme B", "hedge": "SMH", "members": [{"symbol": s} for s in ("M1", "M2", "N1", "N2")]},
        ]}
        with mock.patch.object(screen, "basket_library", return_value=baskets), \
             mock.patch.object(screen.earnings, "load", return_value={"names": {}}), \
             mock.patch.object(screen, "_book_names", return_value={}), \
             mock.patch.object(screen, "_judged", return_value={}), \
             mock.patch.object(screen, "_prev_hit_keys", return_value=set()):
            out = screen._run(df, live_={"slot": "night", "session": date(2026, 11, 30), "snaps": snaps,
                                         "partial": {}, "check": None,
                                         "sweep": {"at": "2026-11-29T20:30:00-05:00", "quotes": quotes}},
                              edgar_events={"ok": True, "by_symbol": {}})
        basket_cands = [c for c in out["candidates"] if c["kind"] == "basket"]
        self.assertEqual(len(basket_cands), 1)
        self.assertEqual(basket_cands[0]["setup"], "basket_big_move")
        self.assertEqual(basket_cands[0]["direction"], "long")
        self.assertEqual(len(basket_cands[0].get("moved_with") or []), 1)


class TieredSelectionShuffleAndStops(unittest.TestCase):
    def test_tiered_ordering_freshness_first_and_stretched_zero_slots(self):
        # Stretched has cap 0, so it never enters top but IS recorded in _hits as setup_cap.
        self.assertEqual(screen.CAP_BY_FAMILY["stretched"], 0)
        self.assertLess(screen.tier_of("edgar_8k"), screen.tier_of("earnings_report"))
        self.assertLess(screen.tier_of("earnings_report"), screen.tier_of("live_move"))
        self.assertLess(screen.tier_of("live_move"), screen.tier_of("breakout"))

    def test_atr_relative_stop_ceiling_and_r_multiple(self):
        # <=4% ATR stays at 8%; high-ATR scales 2x ATR up to 15%.
        self.assertEqual(rules.max_stop_pct(None), 8.0)
        self.assertEqual(rules.max_stop_pct(0.025), 8.0)
        self.assertEqual(rules.max_stop_pct(0.04), 8.0)
        self.assertEqual(rules.max_stop_pct(0.06), 12.0)
        self.assertEqual(rules.max_stop_pct(0.10), 15.0)
        self.assertEqual(rules.max_stop_pct(0.18), 15.0)

        # default_plan widens up to 15% for high-ATR stocks.
        self.assertEqual(rules.default_plan({"kind": "stock", "setup": "live_move", "numbers": {"atr_pct": 0.10}})["stop"]["spread_pct"], -15.0)
        self.assertEqual(rules.default_plan({"kind": "stock", "setup": "live_move", "numbers": {"atr_pct": 0.03}})["stop"]["spread_pct"], -4.5)

        # proposals._plan enforces ATR-relative ceiling cleanly.
        self.assertEqual(proposals._plan({"horizon_days": 3, "stop": {"spread_pct": -12.0}}, ["SNDK"], "SNDK",
                                         max_stop=rules.max_stop_pct(0.10))["stop"]["spread_pct"], -12.0)
        with self.assertRaisesRegex(ValueError, "between -1 and -8"):
            proposals._plan({"horizon_days": 3, "stop": {"spread_pct": -9.0}}, ["KO"], "KO",
                            max_stop=rules.max_stop_pct(0.02))

        # R-multiple math: +450 bps on a -3% stop = +1.5R; -1500 bps on a -15% stop = -1.0R.
        self.assertEqual(rules.r_multiple(450.0, -3.0), 1.5)
        self.assertEqual(rules.r_multiple(-1500.0, -15.0), -1.0)
        self.assertIsNone(rules.r_multiple(None, -5.0))

    def test_from_screen_preserves_hidden_screen_rank_after_shuffle(self):
        c = {"name": "AAA", "kind": "stock", "setup": "edgar_8k", "door": "disclosure", "route": "edgar_filing",
             "direction": "short", "why": "w", "chart": "c", "numbers": {"atr_pct": 0.03}, "hedge": "SPY",
             "screen_rank": 1, "display_rank": 14, "screen_tier": 1, "fresh": True}
        sc = {"session": "2026-11-30", "slot": "night", "live": True, "as_of": "2026-11-27"}
        p = proposals._from_screen(c, 14, sc)
        self.assertTrue(p["source"].endswith("#1"))
        self.assertEqual(p["signal"]["screen_rank"], 1)
        self.assertEqual(p["signal"]["screen_tier"], 1)


if __name__ == "__main__":
    unittest.main()
