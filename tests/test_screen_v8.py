"""Tests for the live v8 screener (two-channel state-change detection, Stage-0 Headline Bouncer,
unified ERV scoring, greedy submodular sector diversity, and dynamic early stopping).

    uv run python -m unittest tests.test_screen_v8
"""

import json
import unittest
from datetime import date, datetime
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import screen, screen_v8
from factor_rotation.config import NY
from factor_rotation.paper import packets


def _make_bars(symbol: str, n: int = 90, end: str = "2026-12-04", vol: float = 0.025,
               last_ret: float = 0.0, last_vol_mult: float = 1.0, last_range_mult: float = 1.0,
               price: float = 50.0, seed: int = 11) -> pd.DataFrame:
    dates = [d.date() for d in screen.journal._calendar().valid_days("2026-01-02", end)][-n:]
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0, vol, len(dates))
    rets[-1] = last_ret
    closes = price * np.cumprod(1.0 + rets)
    opens = closes / (1.0 + rets * 0.5)
    opens[0] = closes[0]
    base_hi = np.maximum(opens, closes) * (1.0 + vol * 0.45)
    base_lo = np.minimum(opens, closes) * (1.0 - vol * 0.45)
    if last_range_mult != 1.0:
        mid = (opens[-1] + closes[-1]) / 2
        half = mid * vol * last_range_mult
        base_hi[-1] = max(opens[-1], closes[-1], mid + half)
        base_lo[-1] = min(opens[-1], closes[-1], mid - half)
    vols = np.full(len(dates), 1_000_000.0)
    vols[-1] = 1_000_000.0 * last_vol_mult
    return pd.DataFrame({
        "symbol": symbol,
        "date": pd.to_datetime(dates),
        "open": opens,
        "high": base_hi,
        "low": base_lo,
        "close": closes,
        "volume": vols,
        "raw_close": closes,
    })


class SectorNormalization(unittest.TestCase):
    def test_sp_and_nasdaq_sectors_map_to_canonical_names(self):
        with mock.patch.dict(screen_v8.universe.INDEX_STOCK_INFO, {
            "SPTECH": {"sector": "Information Technology"},
            "SMTECH": {"sector": "Technology"},
            "SPHC": {"sector": "Health Care"},
            "SMHC": {"sector": "Healthcare"},
            "SPFIN": {"sector": "Financials"},
            "SMFIN": {"sector": "Finance"},
        }, clear=False):
            self.assertEqual(screen_v8.canonical_sector("SPTECH", "XLK"), "Technology")
            self.assertEqual(screen_v8.canonical_sector("SMTECH", "XLK"), "Technology")
            self.assertEqual(screen_v8.canonical_sector("SPHC", "XLV"), "Health Care")
            self.assertEqual(screen_v8.canonical_sector("SMHC", "XLV"), "Health Care")
            self.assertEqual(screen_v8.canonical_sector("SPFIN", "XLF"), "Financials")
            self.assertEqual(screen_v8.canonical_sector("SMFIN", "XLF"), "Financials")


class Part1TwoChannelDetection(unittest.TestCase):
    def setUp(self):
        self.days = screen._Days(date(2026, 12, 4))
        self.spy_ret = pd.Series(0.0, index=pd.to_datetime([d.date() for d in screen.journal._calendar().valid_days("2026-01-02", "2026-12-04")][-90:]))

    def test_pinned_cash_buyout_and_delisting_8k_301_are_rejected(self):
        # Pinned cash buyout: 0.25% daily vol (ATR < 1%), even on 6x final-day arb volume
        df_buyout = _make_bars("AES", vol=0.0025, last_ret=0.001, last_vol_mult=6.0, price=15.0)
        f_b = screen._features(df_buyout)
        self.assertIsNone(screen_v8._symbol_candidate(
            "AES", f_b, "SPY", {"corr_60d": 0.1, "beta_60d": 0.05}, self.spy_ret, 0.0, {}, self.days, None, {},
        ))

        # 8-K Item 3.01 delisting notice (e.g. VAL / PSNL / HZO closed buyout) is rejected even on 7x volume
        df_val = _make_bars("VAL", vol=0.03, last_ret=0.005, last_vol_mult=7.0)
        f_v = screen._features(df_val)
        ed = [{"setup": "edgar_8k", "items": ["1.02", "3.01"], "url": "https://www.sec.gov/Archives/edgar/data/1/000000000000000001/a.htm",
               "why": "filed 8-K: delisting notice (8-K 3.01)"}]
        self.assertIsNone(screen_v8._symbol_candidate(
            "VAL", f_v, "OIH", {"corr_60d": 0.6, "beta_60d": 1.0}, self.spy_ret, 0.0, {}, self.days, ed, {},
        ))

    def test_routine_6k_requires_tape_energy_while_rare_13d_passes_unconditionally(self):
        df_quiet = _make_bars("TAK", vol=0.02, last_ret=0.004, last_vol_mult=1.0)
        f_q = screen._features(df_quiet)
        ed_6k = [{"setup": "edgar_6k", "url": "https://www.sec.gov/Archives/edgar/data/1/000000000000000002/6k.htm",
                  "why": "filed Form 6-K on 2026-12-04"}]
        self.assertIsNone(screen_v8._symbol_candidate(
            "TAK", f_q, "XLV", {"corr_60d": 0.5, "beta_60d": 0.8}, self.spy_ret, 0.0, {}, self.days, ed_6k, {},
        ))

        # Same 6-K on a -6% / 3.5x volume shock DOES fire as B:tape+filing
        df_shock = _make_bars("GMAB", vol=0.02, last_ret=-0.06, last_vol_mult=3.5)
        f_s = screen._features(df_shock)
        c_6k = screen_v8._symbol_candidate(
            "GMAB", f_s, "XLV", {"corr_60d": 0.5, "beta_60d": 0.8, "weak": False}, self.spy_ret, 0.0, {}, self.days, ed_6k, {},
        )
        self.assertIsNotNone(c_6k)
        self.assertEqual(c_6k["channel"], "B:tape+filing")
        self.assertEqual(c_6k["direction"], "short")

        # Initial 13D fires unconditionally even on a flat day
        ed_13d = [{"setup": "edgar_13d", "direction": "long", "filed": "2026-12-04",
                   "url": "https://www.sec.gov/Archives/edgar/data/1/000000000000000003/13d.htm",
                   "why": "filed initial activist Schedule 13D on 2026-12-04"}]
        c_13d = screen_v8._symbol_candidate(
            "CLBT", f_q, "XLK", {"corr_60d": 0.5, "beta_60d": 1.0, "weak": False}, self.spy_ret, 0.0, {}, self.days, ed_13d, {},
        )
        self.assertIsNotNone(c_13d)
        self.assertEqual(c_13d["channel"], "A2:edgar_13d")
        self.assertEqual(c_13d["bouncer_m"], 3)

    def test_high_volume_reversal_day_triggers_channel_b(self):
        # Flat close (+0.4%) but massive 4.5x volume and wide intraday battle range (>= 2 ATR)
        df_rev = _make_bars("NKE", vol=0.025, last_ret=0.004, last_vol_mult=4.5, last_range_mult=2.2)
        f_r = screen._features(df_rev)
        c = screen_v8._symbol_candidate(
            "NKE", f_r, "XLY", {"corr_60d": 0.65, "beta_60d": 1.0, "weak": False}, self.spy_ret, 0.0, {}, self.days, None, {},
        )
        self.assertIsNotNone(c)
        self.assertEqual(c["setup"], "tape_shock")
        self.assertEqual(c["channel"], "B:tape_shock")
        self.assertGreaterEqual(c["tape_energy"], 2.0)


class Part2BouncerErvAndSubmodular(unittest.TestCase):
    def test_bouncer_kills_boilerplate_and_guards_unexplained_tape_shocks(self):
        cands = [
            {"name": "NVST", "channel": "B:tape+filing", "tape_energy": 2.2, "z_ret": 1.2, "m_prior": 2,
             "bouncer_m": 2, "bouncer_why": "", "why": "filed 8-K 1.02", "numbers": {"ret_1d": -0.02, "vol_ratio": 2.5},
             "primary_links": ["https://www.sec.gov/Archives/edgar/data/1/000000000000000010/8k.htm"]},
            {"name": "BIIB", "channel": "B:tape_shock", "tape_energy": 5.3, "z_ret": 4.8, "m_prior": 1,
             "bouncer_m": 1, "bouncer_why": "", "why": "+16.5% on 6.1x vol", "numbers": {"ret_1d": 0.165, "vol_ratio": 6.1}},
        ]
        # Mock bouncer tries to kill BOTH NVST (routine refi) AND BIIB (unexplained tape shock)
        fake_reply = {"text": json.dumps({"scores": [
            {"name": "NVST", "m": 0, "why": "Routine credit facility refinancing"},
            {"name": "BIIB", "m": 0, "why": "Might be priced in already"},
        ]}), "cost_usd": 0.03}
        kept, killed, meta = screen_v8.bounce_hits(
            cands, "2026-12-07", "night", caps={"NVST": 4e9, "BIIB": 38e9},
            runner=lambda *a, **kw: fake_reply,
            excerpt_fetcher=lambda cs: {"NVST": "Replaced existing revolving credit agreement with 5-year facility."},
        )
        self.assertTrue(meta["ran"])
        self.assertEqual([c["name"] for c in killed], ["NVST"])
        self.assertEqual([c["name"] for c in kept], ["BIIB"])
        # Guardrail clamped BIIB's m=0 -> m=1!
        self.assertEqual(kept[0]["bouncer_m"], 1)
        self.assertIn("[guarded]", kept[0]["bouncer_why"])

    def test_bouncer_fails_open_on_error(self):
        cands = [{"name": "DOCU", "channel": "A1:earnings", "tape_energy": 4.0, "z_ret": 3.0, "m_prior": 3,
                  "bouncer_m": 3, "bouncer_why": "", "why": "earnings", "numbers": {"ret_1d": 0.12, "vol_ratio": 4.0}}]
        kept, killed, meta = screen_v8.bounce_hits(
            cands, "2026-12-07", "night",
            runner=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("api offline")),
            excerpt_fetcher=lambda cs: {},
        )
        self.assertFalse(meta["ran"])
        self.assertEqual(len(kept), 1)
        self.assertEqual(killed, [])
        self.assertEqual(kept[0]["bouncer_m"], 3)

    def test_submodular_diversity_and_dynamic_early_stopping(self):
        # 5 identical Technology longs + 1 Health Care long + 1 weak filler below floor
        cands = []
        for i in range(5):
            cands.append({
                "name": f"TECH{i}", "hedge": "XLK", "direction": "long", "sector": "Technology",
                "baskets": ["Software"], "erv_score": 4.2 - i * 0.05,
            })
        cands.append({"name": "HLTH0", "hedge": "XLV", "direction": "long", "sector": "Health Care",
                      "baskets": [], "erv_score": 3.8})
        cands.append({"name": "WEAK0", "hedge": "XLU", "direction": "long", "sector": "Utilities",
                      "baskets": [], "erv_score": 1.6})

        chosen, rest = screen_v8.select_candidates(cands, max_k=25, floor=2.0)
        names = [c["name"] for c in chosen]
        # WEAK0 stopped by dynamic floor (1.6 < 2.0) and excess correlated TECH names stopped once penalized < 2.0
        self.assertNotIn("WEAK0", names)
        self.assertEqual(names[0], "TECH0")
        self.assertEqual(names[1], "HLTH0")
        self.assertIn("WEAK0", [c["name"] for c in rest])
        self.assertLess(len(chosen), 5)


class EndToEndV8Run(unittest.TestCase):
    def test_run_v8_live_produces_shuffled_candidates_no_baskets_and_records_hits(self):
        spy = _make_bars("SPY", vol=0.01, last_ret=0.0, seed=1)
        xlk = _make_bars("XLK", vol=0.012, last_ret=0.0, seed=2)
        biib = _make_bars("BIIB", vol=0.025, last_ret=0.14, last_vol_mult=5.5, seed=3)
        aes = _make_bars("AES", vol=0.002, last_ret=0.001, last_vol_mult=6.0, price=15.0, seed=4)
        quiet = _make_bars("KO", vol=0.015, last_ret=0.002, last_vol_mult=0.9, seed=5)
        frame = pd.concat([spy, xlk, biib, aes, quiet], ignore_index=True)

        snaps = {
            s: {"date": date(2026, 12, 4), "at": "2026-12-04T19:00:00-05:00", "phase": "post",
                "regular": {"close": float(df["close"].iloc[-1]), "minutes": 390, "fraction": 1.0}}
            for s, df in (("SPY", spy), ("XLK", xlk), ("BIIB", biib), ("AES", aes), ("KO", quiet))
        }
        live_ctx = {"slot": "night", "session": date(2026, 12, 7), "snaps": snaps, "partial": {}, "check": None, "sweep": None}

        with mock.patch.object(screen, "_book_names", return_value={}), \
             mock.patch.object(screen, "_judged", return_value={}), \
             mock.patch.object(screen, "_prev_hit_keys", return_value=set()), \
             mock.patch.object(screen_v8, "basket_library", return_value={"baskets": []}), \
             mock.patch.object(screen_v8.earnings, "load", return_value={"names": {}}):
            out = screen_v8.run_v8(frame, live_=live_ctx, edgar_events={"ok": True, "by_symbol": {}}, bounce=False)

        self.assertEqual(out["screen_version"], "v8")
        cand_names = [c["name"] for c in out["candidates"]]
        self.assertEqual(cand_names, ["BIIB"])
        self.assertNotIn("AES", cand_names)
        self.assertNotIn("KO", cand_names)
        self.assertEqual(out["candidates"][0]["screen_rank"], 1)
        self.assertIn("_hits", out)
        self.assertEqual(len(out["_hits"]["hits"]), 1)
        self.assertEqual(out["_hits"]["hits"][0]["status"], "listed")

    def test_market_packet_renders_theme_notes(self):
        md = packets.market_packet(
            now=datetime(2026, 12, 6, 19, 30, tzinfo=NY),
            quotes_fn=lambda syms: [],
            rss_fn=lambda: [],
            theme_notes=[{"name": "Semiconductors", "direction": "long", "summary": "Semiconductors vs XLK: +3.1% (+2.4 sd, 85% breadth)"}],
        )
        self.assertIn("Coordinated Thematic Basket Moves", md)
        self.assertIn("Semiconductors", md)


if __name__ == "__main__":
    unittest.main()
