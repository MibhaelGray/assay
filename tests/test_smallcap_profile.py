"""Tests for the isolated small-cap profile (`FR_PROFILE=smallcap`)."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from factor_rotation import journal, passes, profiles, screen, screen_v8, smallcap, universe
from factor_rotation.paper import book, entries, features, jury, learn, packets, replay

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "launchd"))
import clock as launchd_clock  # noqa: E402
import install as launchd_install  # noqa: E402

NY = ZoneInfo("America/New_York")


class _ProfileRestoreMixin:
    def setUp(self):
        super().setUp()
        self._orig_env = {k: os.environ.get(k) for k in ("FR_PROFILE", "FR_JOURNAL_DIR", "FR_SMALLCAP_SEND")}
        profiles.apply("swing")

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        profiles.apply(os.environ.get("FR_PROFILE", "swing"))
        super().tearDown()


class ProfileIsolationTests(_ProfileRestoreMixin, unittest.TestCase):
    def test_apply_switches_all_module_paths_and_restores_cleanly(self):
        self.assertEqual(profiles.active().name, "swing")
        self.assertEqual(journal.JOURNAL, Path("journal"))
        self.assertEqual(book.ROOT, Path("journal/paper"))
        self.assertEqual(packets.ROOT, Path("data/pass-packets"))
        self.assertEqual(features.ROOT, Path("data/features"))
        self.assertEqual(replay.ROOT, Path("data/replays"))
        self.assertEqual(passes.DRAFTS, Path("data/pass-drafts"))
        self.assertEqual(passes.LOGS, Path("data/pass-logs"))
        self.assertTrue(profiles.active().live_orders)
        self.assertEqual(universe.cap_tier("ACME", "stock"), "large_mid")

        prof = profiles.apply("smallcap")
        self.assertEqual(prof.name, "smallcap")
        self.assertFalse(prof.live_orders)
        self.assertEqual(prof.benchmark, "IWM")
        self.assertEqual(prof.default_hedge, "IWM")
        self.assertEqual(prof.min_hedge_corr, 0.50)
        self.assertEqual(prof.max_candidates, 20)
        self.assertEqual(prof.slots, ("morning", "midday"))
        self.assertEqual(journal.JOURNAL, Path("journal_smallcap"))
        self.assertEqual(book.ROOT, Path("journal_smallcap/paper"))
        self.assertEqual(packets.ROOT, Path("data/smallcap/pass-packets"))
        self.assertEqual(features.ROOT, Path("data/smallcap/features"))
        self.assertEqual(replay.ROOT, Path("data/smallcap/replays"))
        self.assertEqual(passes.DRAFTS, Path("data/smallcap/pass-drafts"))
        self.assertEqual(passes.LOGS, Path("data/smallcap/pass-logs"))
        self.assertEqual(universe.cap_tier("ACME", "stock"), "smallcap")
        self.assertEqual(universe.cap_tier("IWM", "etf"), "etf_basket")
        self.assertIn("Russell 2000 / IWM", replay._active_system_prompt())
        self.assertIn("Russell 2000 / IWM", jury._active_rubric())

        profiles.apply("swing")
        self.assertEqual(journal.JOURNAL, Path("journal"))
        self.assertEqual(book.ROOT, Path("journal/paper"))
        self.assertNotIn("Russell 2000", replay._active_system_prompt())


class SmallCapUniverseHygieneTests(unittest.TestCase):
    def test_operating_filters_funds_spacs_reits_and_tags_biotech(self):
        rows = [
            {"symbol": "ACME", "name": "Acme Industrial Corp Common Stock", "cap": 850e6,
             "sector": "Industrials", "industry": "Industrial Machinery", "country": "United States"},
            {"symbol": "BIOX", "name": "BioX Therapeutics Inc. Common Stock", "cap": 600e6,
             "sector": "Health Care", "industry": "Biotechnology: Pharmaceutical Preparations", "country": "United States"},
            # Rejects: REIT, SPAC, BDC, CEF, Royalty Trust, warrant, non-alpha
            {"symbol": "REITX", "name": "Apex Real Estate Investment Trust", "cap": 900e6,
             "sector": "Real Estate", "industry": "Real Estate Investment Trusts", "country": "United States"},
            {"symbol": "SPAC", "name": "Horizon Acquisition Corp. Class A", "cap": 500e6,
             "sector": "Finance", "industry": "Blank Checks", "country": "United States"},
            {"symbol": "BDCX", "name": "Main Street Capital BDC Inc.", "cap": 900e6,
             "sector": "Finance", "industry": "Investment Managers", "country": "United States"},
            {"symbol": "CEFX", "name": "Liberty Income Fund", "cap": 700e6,
             "sector": "Finance", "industry": "Trusts", "country": "United States"},
            {"symbol": "ROYL", "name": "Permian Basin Royalty Trust", "cap": 700e6,
             "sector": "Energy", "industry": "Oil & Gas Production", "country": "United States"},
            {"symbol": "ACMEW", "name": "Acme Industrial Warrant", "cap": 850e6,
             "sector": "Industrials", "industry": "Industrial Machinery", "country": "United States"},
            {"symbol": "BRK^A", "name": "Preferred Share Corp", "cap": 850e6,
             "sector": "Finance", "industry": "Banks", "country": "United States"},
        ]
        kept = [r["symbol"] for r in rows if smallcap.operating(r)]
        self.assertEqual(kept, ["ACME", "BIOX"])
        self.assertFalse(smallcap.is_biotech("Industrial Machinery"))
        self.assertTrue(smallcap.is_biotech("Biotechnology: Pharmaceutical Preparations"))
        self.assertTrue(smallcap.is_biotech("Biotechnology: Biological Products (No Diagnostic Substances)"))
        self.assertFalse(smallcap.is_biotech("Biotechnology: Laboratory Analytical Instruments"))

    def test_build_enforces_hysteresis_price_and_history_length(self):
        rows = [
            {"symbol": "NEWOK", "name": "New Operating Corp Common Stock", "cap": 600e6,
             "sector": "Industrials", "industry": "Machinery", "country": "United States"},
            {"symbol": "BIOX", "name": "BioX Therapeutics Inc. Common Stock", "cap": 700e6,
             "sector": "Health Care", "industry": "Biotechnology: Pharmaceutical Preparations", "country": "United States"},
            {"symbol": "NEWLOW", "name": "Low Vol Corp Common Stock", "cap": 600e6,
             "sector": "Industrials", "industry": "Machinery", "country": "United States"},
            {"symbol": "KEPT", "name": "Kept Hysteresis Corp Common Stock", "cap": 200e6,
             "sector": "Technology", "industry": "Software", "country": "United States"},
            {"symbol": "YOUNG", "name": "Recent IPO Corp Common Stock", "cap": 700e6,
             "sector": "Technology", "industry": "Software", "country": "United States"},
            {"symbol": "PENNY", "name": "Cheap Micro Corp Common Stock", "cap": 500e6,
             "sector": "Technology", "industry": "Software", "country": "United States"},
        ]
        vols = {
            "NEWOK": {"price": 20.0, "sessions": 250, "usd_volume_20d": 8e6, "usd_volume_60d": 8e6},
            "BIOX": {"price": 14.0, "sessions": 250, "usd_volume_20d": 10e6, "usd_volume_60d": 9e6},
            "NEWLOW": {"price": 20.0, "sessions": 250, "usd_volume_20d": 4e6, "usd_volume_60d": 4e6},
            "KEPT": {"price": 11.0, "sessions": 250, "usd_volume_20d": 4e6, "usd_volume_60d": 4e6},
            "YOUNG": {"price": 25.0, "sessions": 120, "usd_volume_20d": 9e6, "usd_volume_60d": 9e6},
            "PENNY": {"price": 3.5, "sessions": 250, "usd_volume_20d": 9e6, "usd_volume_60d": 9e6},
        }
        doc, change = smallcap.build(
            today=date(2026, 12, 6),
            rows=rows,
            vols=lambda _: vols,
            now={"KEPT": {"name": "Kept", "added": "2026-11-01"}},
        )
        self.assertEqual(sorted(doc["stocks"]), ["BIOX", "KEPT", "NEWOK"])
        self.assertTrue(doc["stocks"]["BIOX"]["biotech"])
        self.assertFalse(doc["stocks"]["NEWOK"]["biotech"])
        self.assertEqual(change["biotech"], 1)
        self.assertEqual(change["added"], ["BIOX", "NEWOK"])
        self.assertEqual(change["left"], {})


class SmallCapScreeningAndScoringTests(_ProfileRestoreMixin, unittest.TestCase):
    def test_hedge_picker_uses_iwm_fallback_and_higher_corr_threshold(self):
        rng = np.random.default_rng(7)
        idx = pd.date_range("2026-01-01", periods=80, freq="B")
        base = pd.Series(rng.normal(0.0, 0.015, 80), index=idx)
        noise = pd.Series(rng.normal(0.0, 0.03, 80), index=idx)
        # Stock with ~0.44 correlation to XLK -> passes 0.40 (swing) but falls back to IWM at 0.50 (smallcap)
        stock_rets = 0.45 * base + noise
        rets = pd.DataFrame({
            "SMX": stock_rets,
            "XLK": base,
            "IWM": 0.20 * base + pd.Series(rng.normal(0.0, 0.015, 80), index=idx),
            "SPY": 0.15 * base + pd.Series(rng.normal(0.0, 0.012, 80), index=idx),
        })
        hdg_sc, fit_sc = screen._pick_hedge(
            "SMX", rets, None,
            default_hedge="IWM", min_corr=0.50,
        )
        if fit_sc["corr_60d"] < 0.50:
            self.assertEqual(hdg_sc, "IWM")
        # High correlation (>= 0.80) picks XLK
        rets["SMH_FIT"] = 0.90 * base + 0.1 * noise
        hdg_hi, fit_hi = screen._pick_hedge(
            "SMH_FIT", rets, None,
            default_hedge="IWM", min_corr=0.50,
        )
        self.assertEqual(hdg_hi, "XLK")
        self.assertGreaterEqual(fit_hi["corr_60d"], 0.50)

    def test_channel_a_erv_boost_and_smallcap_no_filing_spike_warning(self):
        cand_a = {"channel": "A2:rare_edgar", "m_prior": 2.0, "tape_energy": 2.5, "numbers": {"atr_pct": 0.035}, "hedge_fit": {"corr_60d": 0.60}, "fresh": True}
        cand_b = {"channel": "B:tape_shock", "m_prior": 2.0, "tape_energy": 2.5, "numbers": {"atr_pct": 0.035}, "hedge_fit": {"corr_60d": 0.60}, "fresh": True}
        base_a = screen_v8.compute_erv(cand_a, 800e6, channel_a_boost=0.0)
        boost_a = screen_v8.compute_erv(cand_a, 800e6, channel_a_boost=0.40)
        self.assertAlmostEqual(boost_a - base_a, 0.40, places=3)
        base_b = screen_v8.compute_erv(cand_b, 800e6, channel_a_boost=0.0)
        boost_b = screen_v8.compute_erv(cand_b, 800e6, channel_a_boost=0.40)
        self.assertEqual(base_b, boost_b)

        # Build synthetic daily bars with a big no-filing up-spike on the last bar
        dates = pd.bdate_range("2026-06-01", periods=70)
        closes = np.full(70, 20.0)
        closes[-1] = 22.0  # +10% spike
        vols = np.full(70, 500_000.0)  # $10M ADV
        vols[-1] = 2_000_000.0  # 4x RVOL
        df = pd.DataFrame({
            "date": dates,
            "open": closes * 0.99,
            "high": closes * 1.02,
            "low": closes * 0.98,
            "close": closes,
            "volume": vols,
        })
        iwm = pd.DataFrame({"open": 200.0, "high": 202.0, "low": 199.0, "close": 200.0, "volume": 10_000_000.0}, index=dates)
        feat = screen._features(df)
        rets = pd.DataFrame({"BIOX": df.set_index("date")["close"].pct_change(), "IWM": iwm["close"].pct_change()})

        cand = screen_v8._symbol_candidate(
            "BIOX", feat, "IWM", {"corr_60d": 0.55, "beta_60d": 1.1, "weak": False},
            rets["IWM"], 0.0, {}, screen._Days(dates[-1].date()), [], {},
            slot=None,
            min_dollar_volume=5_000_000.0, min_atr_pct=0.015,
            smallcap_info={"biotech": True, "market_cap": 600_000_000},
        )
        self.assertIsNotNone(cand)
        self.assertTrue(cand["biotech"])
        self.assertIn("smallcap_warning", cand)
        self.assertIn("40-50 bp", cand["smallcap_warning"])

    def test_shadow_order_guard_and_shadow_marks_and_iwm_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "journal_smallcap"
            profiles.apply("smallcap")
            os.environ["FR_JOURNAL_DIR"] = str(jdir)
            journal.JOURNAL = jdir
            book.ROOT = jdir / "paper"

            # 1. Paper order routing must refuse on smallcap unless FR_SMALLCAP_SEND=1
            res = asyncio.run(entries.run(dry=False))
            self.assertTrue(res["dry_run"])
            self.assertIn("shadow-scored", res["note"])

            # 2. record_shadow_marks writes pass-time prices & marks slot handled with zero trades
            sess = date(2026, 12, 8)
            props_doc = {
                "session": sess.isoformat(),
                "passes": [{"pass": "morning", "at": "2026-12-08T10:15:00-05:00"}],
                "proposals": [{
                    "id": "2026-12-08-P01", "session": sess.isoformat(), "pass": "morning",
                    "name": "ACME", "kind": "stock", "direction": "long",
                    "long": ["ACME"], "short": ["IWM"], "decision": "take", "conviction": 3,
                    "plan": {"horizon_days": 5, "stop": {"spread_pct": -5.0}},
                }],
            }
            (jdir / "paper" / "proposals").mkdir(parents=True, exist_ok=True)
            (jdir / "paper" / "proposals" / f"{sess}.json").write_text(json.dumps(props_doc))

            fake_prices = {"ACME": 25.0, "IWM": 220.0, "SPY": 600.0}
            mark_res = entries.record_shadow_marks(
                sess, "morning",
                now=datetime(2026, 12, 8, 10, 16, tzinfo=NY),
                prices_fn=lambda syms: {s: fake_prices[s] for s in syms if s in fake_prices},
            )
            self.assertTrue(mark_res["recorded"])
            saved = entries.load(sess)
            self.assertEqual(saved["handled"], ["morning"])
            self.assertEqual(saved["trades"], [])
            self.assertEqual(saved["marks"]["morning"]["prices"]["ACME"], 25.0)
            self.assertEqual(saved["marks"]["morning"]["prices"]["IWM"], 220.0)

            # 3. Benchmark scoring uses IWM (+100 bp) instead of SPY (+0 bp) on smallcap profile
            dates = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]
            px_rows = []
            for d_s, ac, iw in zip(dates, [25.5, 25.8, 26.0, 26.2, 26.25, 26.25], [220.5, 221.0, 221.5, 222.0, 222.2, 222.2]):
                px_rows.append({"date": pd.Timestamp(d_s), "symbol": "ACME", "close": ac, "raw_close": ac})
                px_rows.append({"date": pd.Timestamp(d_s), "symbol": "IWM", "close": iw, "raw_close": iw})
                px_rows.append({"date": pd.Timestamp(d_s), "symbol": "SPY", "close": 600.0, "raw_close": 600.0})
            px_df = pd.DataFrame(px_rows)
            with mock.patch("factor_rotation.journal._bars_settled", return_value=True):
                out = learn._mark_outcome(
                    props_doc["proposals"][0],
                    px_df,
                    ix=None,
                    today=date(2026, 12, 16),
                    marks=saved["marks"]["morning"],
                )
            self.assertEqual(out["spy_bps"], 100.0)  # IWM 220 -> 222.2 = +1.00% (+100 bp), NOT SPY (0 bp)
            self.assertEqual(out["benchmark"], "IWM")  # the verdict table names what spy_bps measured

    def test_verdict_table_carries_small_cap_fields_and_benchmark(self):
        from factor_rotation.paper import dataset, proposals
        for c in ("iwm_ret_1d", "biotech", "smallcap_warning"):
            self.assertEqual(dataset.ROLE[c], "decision", c)
        self.assertEqual(dataset.ROLE["benchmark"], "outcome")
        # the screen's small-cap tags survive into the verdict's stored signal, where the table reads them
        sig = proposals._signal({"why": "x", "biotech": True, "smallcap_warning": "fades"})
        self.assertEqual((sig["biotech"], sig["smallcap_warning"]), (True, "fades"))
        self.assertNotIn("biotech", proposals._signal({"why": "x"}))

    def test_fingerprint_is_per_book(self):
        from factor_rotation.paper import versions
        profiles.apply("swing")
        main = versions.book_parts()
        main_prompts = [f.name for rel in main["prompts"] for f in versions._files(rel)]
        self.assertTrue(main_prompts and not any(n.startswith("smallcap-") for n in main_prompts))
        self.assertNotIn("src/factor_rotation/smallcap_stocks.json", main["screen"])
        profiles.apply("smallcap")
        sc = versions.book_parts()
        sc_prompts = [f.name for rel in sc["prompts"] for f in versions._files(rel)]
        self.assertTrue(all(n.startswith("smallcap-") or n == "profiles.py" for n in sc_prompts))
        self.assertIn("profiles.py", sc_prompts)
        self.assertIn("src/factor_rotation/smallcap_stocks.json", sc["screen"])
        self.assertIn("src/factor_rotation/smallcap.py", sc["screen"])
        # a small-cap universe edit moves only the small-cap book's screen hash
        real = versions._hash
        moved = lambda rels: "changed" if "src/factor_rotation/smallcap_stocks.json" in rels else real(rels)  # noqa: E731
        with mock.patch.object(versions, "_hash", moved):
            self.assertEqual(versions.fingerprint()["screen"], "changed")
            profiles.apply("swing")
            self.assertNotEqual(versions.fingerprint()["screen"], "changed")

    def test_night_pass_refused_on_smallcap_and_clock_opt_in(self):
        profiles.apply("smallcap")
        out = passes._run("night", shadow=True)
        self.assertFalse(out["ok"])
        self.assertIn("not enabled for profile 'smallcap'", out["error"])

        # Launchd clock includes smallcap jobs ONLY when their plists are installed
        with tempfile.TemporaryDirectory() as tmp:
            agents = Path(tmp)
            with mock.patch.object(launchd_clock, "AGENTS", agents):
                base_jobs = {j for _, j in launchd_clock.todays(date(2026, 12, 8))}
                self.assertNotIn("smallcap-morning", base_jobs)
                for job in launchd_install.SMALLCAP_SCHEDULE:
                    (agents / f"{launchd_install.LABEL.format(job)}.plist").write_text("<plist/>")
                with_sc = {j for _, j in launchd_clock.todays(date(2026, 12, 8))}
                self.assertIn("smallcap-morning", with_sc)
                self.assertIn("smallcap-midday", with_sc)
                self.assertIn("smallcap-bars", with_sc)
                self.assertIn("smallcap-nightly", with_sc)


if __name__ == "__main__":
    unittest.main()
