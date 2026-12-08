"""Tests for Meridian R2 data lake PIT client, packet/screen/side/feature/replay hooks, and quant_lab."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import caps, meridian, quant_lab, screen, screen_v8
from factor_rotation.config import NY
from factor_rotation.paper import features, packets, replay


def _write_fake_meridian_cache(root: Path) -> Path:
    mdir = root / "meridian"
    mdir.mkdir(parents=True, exist_ok=True)

    # 1. Sharadar DAILY (note: Sharadar units are $M -> scaled x1e6 to $)
    pd.DataFrame([
        {"ticker": "ACME", "date": pd.Timestamp("2026-11-20"), "marketcap": 1200.0, "ev": 1400.0, "pe": 18.0, "ps": 3.5, "pb": 2.1, "evebitda": 11.2},
        {"ticker": "ACME", "date": pd.Timestamp("2026-11-25"), "marketcap": 1500.0, "ev": 1700.0, "pe": 22.0, "ps": 4.2, "pb": 2.5, "evebitda": 13.5},
        {"ticker": "GOOGL", "date": pd.Timestamp("2026-11-20"), "marketcap": 2500000.0, "ev": 2450000.0, "pe": 24.0, "ps": 7.0, "pb": 6.0, "evebitda": 18.0},
        {"ticker": "GOOG", "date": pd.Timestamp("2026-11-20"), "marketcap": 2500000.0, "ev": 2450000.0, "pe": 24.0, "ps": 7.0, "pb": 6.0, "evebitda": 18.0},
    ]).to_parquet(mdir / "daily_recent.parquet", index=False)

    # 2. Sharadar SF1 ART (strictly PIT via datekey <= as_of)
    sf1_rows = []
    # 5 quarterly ART snapshots for ACME (last one filed AFTER 2026-11-20 to verify zero lookahead!)
    dates = [
        ("2025-08-05", "2025-06-30", 300e6, 100e6, 10e6, 20e6, 100e6),
        ("2025-11-05", "2025-09-30", 320e6, 100e6, 12e6, 22e6, 102e6),
        ("2026-02-20", "2025-12-31", 340e6, 100e6, 15e6, 25e6, 104e6),
        ("2026-05-08", "2026-03-31", 360e6, 100e6, 18e6, 28e6, 108e6),
        ("2026-08-08", "2026-06-30", 390e6, 100e6, 20e6, -40e6, 120e6),   # +20% YoY dilution, burning -$40M FCF -> 4Q runway with $40M cash
        ("2026-11-24", "2026-09-30", 999e6, 100e6, 99e6, 99e6, 120e6),    # FUTURE filing relative to 2026-11-20!
    ]
    for dk, rp, rev, _gp, opinc, fcf, sh in dates:
        sf1_rows.append({
            "ticker": "ACME", "dimension": "ART", "datekey": pd.Timestamp(dk), "reportperiod": pd.Timestamp(rp),
            "calendardate": pd.Timestamp(rp), "fiscalperiod": "2026Q2",
            "revenueusd": rev, "gp": rev * 0.65, "ebitdausd": opinc * 1.2, "opinc": opinc, "netinccmnusd": opinc * 0.8,
            "fcf": fcf, "cashnequsd": 40e6, "debtusd": 240e6, "equityusd": 400e6, "assets": 700e6, "liabilities": 300e6,
            "grossmargin": 0.65, "netmargin": 0.05, "ebitdamargin": 0.12, "roa": 0.05, "roe": 0.08, "roic": 0.07,
            "currentratio": 1.8, "de": 0.6, "shareswa": sh, "sharesbas": sh, "marketcap": 1200e6,
        })
    # Primary share class GOOGL for secondary GOOG lookup
    sf1_rows.append({
        "ticker": "GOOGL", "dimension": "ART", "datekey": pd.Timestamp("2026-10-30"), "reportperiod": pd.Timestamp("2026-09-30"),
        "calendardate": pd.Timestamp("2026-09-30"), "fiscalperiod": "2026Q3",
        "revenueusd": 350e9, "gp": 200e9, "ebitdausd": 130e9, "opinc": 110e9, "netinccmnusd": 95e9,
        "fcf": 80e9, "cashnequsd": 100e9, "debtusd": 20e9, "equityusd": 300e9, "assets": 400e9, "liabilities": 100e9,
        "grossmargin": 0.57, "netmargin": 0.27, "ebitdamargin": 0.37, "roa": 0.22, "roe": 0.31, "roic": 0.28,
        "currentratio": 2.1, "de": 0.07, "shareswa": 12e9, "sharesbas": 12e9, "marketcap": 2.5e12,
    })
    pd.DataFrame(sf1_rows).to_parquet(mdir / "sf1_recent.parquet", index=False)

    # 3. Sharadar ACTIONS (buyout kill + split note)
    pd.DataFrame([
        {"date": pd.Timestamp("2026-11-18"), "action": "acquisitioncash", "ticker": "DEAD", "name": "DEAD CO", "value": 500.0, "contraticker": "BIG", "contraname": "BIG CO"},
        {"date": pd.Timestamp("2026-11-15"), "action": "split", "ticker": "ACME", "name": "ACME INC", "value": 2.0, "contraticker": "N/A", "contraname": "N/A"},
    ]).to_parquet(mdir / "actions_recent.parquet", index=False)

    # 4. EDGAR 424B5 & 8-K distress (with past AND future available_at to verify PIT!)
    pd.DataFrame([
        {"ticker": "ACME", "cik": "0001", "accession": "0001-26-0001", "form": "424B5", "filed_date": "2026-11-19", "accepted_at": "2026-11-19T21:00:00Z", "available_at": "2026-11-19T21:00:00+00:00"},
        {"ticker": "ACME", "cik": "0001", "accession": "0001-26-0002", "form": "424B5", "filed_date": "2026-11-25", "accepted_at": "2026-11-25T21:00:00Z", "available_at": "2026-11-25T21:00:00+00:00"},
    ]).to_parquet(mdir / "edgar_424b5_forward.parquet", index=False)

    pd.DataFrame([
        {"ticker": "ACME", "cik": "0001", "accession": "0001-26-0003", "form": "8-K", "items": "3.02", "filed_date": "2026-11-18", "accepted_at": "2026-11-18T14:00:00Z", "available_at": "2026-11-18T14:00:00+00:00"},
    ]).to_parquet(mdir / "edgar_8k_distress_forward.parquet", index=False)

    # 5. Sleeve2 SMID 10-Q extraction
    pd.DataFrame([
        {
            "ticker": "ACME", "accession": "0001-26-0004", "form": "10-Q", "filed": "2026-11-10",
            "available_at": "2026-11-10T21:00:00+00:00", "status": "ok", "n_items": 3,
            "payload_json": json.dumps({
                "signals": [{"type": "material_weakness", "direction": "new"}, {"type": "debt_change", "direction": "up"}],
                "links": [{"counterparty": "BigCustomer Corp", "relation": "customer"}],
                "guidance": [{"metric": "revenue", "direction": "down", "low": 80, "high": 90, "unit": "M"}],
            }),
        },
    ]).to_parquet(mdir / "sleeve2_forward_extractions.parquet", index=False)

    # 6. FRED credit spreads
    fred_rows = []
    for i, d_s in enumerate(["2026-11-12", "2026-11-13", "2026-11-14", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]):
        fred_rows.append({"series": "BAMLH0A0HYM2", "date": d_s, "value": 3.20 + 0.06 * i, "snapshot_date": d_s, "available_at": f"{d_s}T22:00:00+00:00"})
        fred_rows.append({"series": "VIXCLS", "date": d_s, "value": 22.0, "snapshot_date": d_s, "available_at": f"{d_s}T22:00:00+00:00"})
        fred_rows.append({"series": "VXVCLS", "date": d_s, "value": 20.0, "snapshot_date": d_s, "available_at": f"{d_s}T22:00:00+00:00"})
    pd.DataFrame(fred_rows).to_parquet(mdir / "fred_credit_daily.parquet", index=False)

    # 7. Positioning: consensus, borrow (multi-day), FINRA SI, smallcap spread
    pd.DataFrame([
        {"snapshot_date": "2026-11-19", "ticker": "ACME", "kind": "yearly", "period": "2026-12", "eps": 2.0, "high": 2.5, "low": 1.5, "n_est": 5.0, "up_4w": 1.0, "down_4w": 4.0, "available_at": "2026-11-19T22:00:00+00:00"},
        {"snapshot_date": "2026-11-25", "ticker": "ACME", "kind": "yearly", "period": "2026-12", "eps": 2.5, "high": 3.0, "low": 2.0, "n_est": 5.0, "up_4w": 5.0, "down_4w": 0.0, "available_at": "2026-11-25T22:00:00+00:00"},
    ]).to_parquet(mdir / "nasdaq_consensus_all.parquet", index=False)

    pd.DataFrame([
        {"snapshot_date": "2026-11-14", "ticker": "ACME", "currency": "USD", "fee_rate_pct": 1.5, "available_shares": 100000.0, "available_at": "2026-11-14T22:00:00+00:00"},
        {"snapshot_date": "2026-11-19", "ticker": "ACME", "currency": "USD", "fee_rate_pct": 4.5, "available_shares": 50000.0, "available_at": "2026-11-19T22:00:00+00:00"},
    ]).to_parquet(mdir / "ibkr_borrow_all.parquet", index=False)

    pd.DataFrame([
        {"settlement_date": "2026-11-13", "ticker": "ACME", "short_shares": 5e6, "days_to_cover": 6.2, "chg_pct": 0.18, "available_at": "2026-11-19T21:00:00+00:00"},
    ]).to_parquet(mdir / "finra_si.parquet", index=False)

    pd.DataFrame([
        {"ticker": "ACME", "trade_date": "2026-11-19", "status": "ok", "spread_bps": 28.5, "available_at": "2026-11-19T20:30:00+00:00"},
    ]).to_parquet(mdir / "smallcap_spreads.parquet", index=False)

    return mdir


class MeridianPITTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write_fake_meridian_cache(self.root)
        self._env = mock.patch.dict(os.environ, {"FR_DATA_ROOT": str(self.root)}, clear=False)
        self._env.start()
        meridian.clear_memory_cache()

    def tearDown(self):
        meridian.clear_memory_cache()
        self._env.stop()
        self._tmp.cleanup()

    def test_strict_pit_gating_blocks_future_filings_and_snapshots(self):
        # As of 2026-11-20: must NOT see 2026-11-24 SF1 (rev=999M), 2026-11-25 DAILY (mcap=1500M), or 2026-11-25 consensus
        fc = meridian.fundamental_card("ACME", "2026-11-20")
        self.assertEqual(fc["market_cap_usd"], 1_200_000_000)   # $M -> $ conversion verified
        self.assertEqual(fc["revenue_ttm"], 390_000_000)        # 2026-08-08 ART, NOT 2026-11-24 future ART!
        self.assertEqual(fc["sf1_datekey"], "2026-08-08")
        self.assertAlmostEqual(fc["share_dilution_yoy"], 0.20, places=3)
        self.assertAlmostEqual(fc["cash_runway_qtrs"], 4.0, places=1)

        # Secondary share class GOOG resolves SF1 from GOOGL
        fc_goog = meridian.fundamental_card("GOOG", "2026-11-20")
        self.assertEqual(fc_goog["revenue_ttm"], 350_000_000_000)

        # Dilution/distress strictly obeys available_at <= as_of
        dd = meridian.dilution_distress("ACME", datetime(2026, 11, 20, 12, 0, tzinfo=NY))
        self.assertTrue(dd["has_takedown_30d"])
        self.assertEqual(len(dd["takedowns"]), 1)
        self.assertEqual(dd["takedowns"][0]["filed"], "2026-11-19")
        self.assertTrue(dd["has_distress_30d"])

        # Positioning strictly obeys available_at <= as_of (sees 11-19 rev_breadth=-0.60, NOT 11-25 +1.0!)
        pos = meridian.positioning("ACME", datetime(2026, 11, 20, 12, 0, tzinfo=NY))
        self.assertAlmostEqual(pos["rev_breadth_4w"], -0.60, places=3)
        self.assertAlmostEqual(pos["borrow_fee_chg_5d"], 3.0, places=3)
        self.assertAlmostEqual(pos["borrow_avail_chg_5d"], -0.5, places=3)
        self.assertAlmostEqual(pos["finra_dtc"], 6.2, places=2)
        self.assertAlmostEqual(pos["smallcap_spread_bps"], 28.5, places=1)

    def test_corporate_actions_kill_buyouts_and_annotate_splits(self):
        ca = meridian.corporate_actions(["DEAD", "ACME"], date(2026, 11, 20), forward_days=0)
        self.assertTrue(ca["DEAD"]["kill"])
        self.assertIn("acquisitioncash", ca["DEAD"]["kill_reason"])
        self.assertFalse(ca["ACME"]["kill"])
        self.assertEqual(ca["ACME"]["events"][0]["action"], "split")

    def test_credit_regime_and_packet_formatters_stay_free_of_side_facts(self):
        cr = meridian.credit_regime("2026-11-20")
        self.assertTrue(cr["vol_backwardation"])
        self.assertTrue(cr["credit_stress"])
        md_credit = meridian.format_credit_markdown("2026-11-20")
        self.assertIn("HY OAS", md_credit)
        self.assertIn("BACKWARDATION", md_credit)

        sec_md = meridian.format_primary_packet_section("ACME", "2026-11-20")
        self.assertIn("$1.20B", sec_md)
        self.assertIn("424B5", sec_md)
        self.assertIn("material_weakness:new", sec_md)
        self.assertIn("BigCustomer Corp", sec_md)
        # Governance check: primary packet NEVER leaks consensus, short interest, or borrow fee!
        for forbidden in ("rev_breadth", "borrow", "short interest", "days to cover"):
            self.assertNotIn(forbidden, sec_md.lower())

    def test_caps_build_with_meridian_uses_exact_daily_marketcap(self):
        doc, info = caps.build(
            today=date(2026, 11, 20),
            want=["ACME", "GOOG"],
            use_meridian=True,
            ask=lambda s: None,
            now={"caps": {}},
        )
        self.assertEqual(info["from_meridian"], 2)
        self.assertEqual(doc["caps"]["ACME"]["cap"], 1_200_000_000)
        self.assertEqual(doc["caps"]["ACME"]["source"], "meridian_sharadar")

    def test_screen_v8_corporate_action_kill_rejects_buyout(self):
        dates = [d.date() for d in screen.journal._calendar().valid_days("2026-01-02", "2026-11-20")][-90:]
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0, 0.025, len(dates))
        rets[-1] = 0.08
        closes = 50.0 * np.cumprod(1.0 + rets)
        df = pd.DataFrame({
            "symbol": "DEAD", "date": pd.to_datetime(dates),
            "open": closes * 0.99, "high": closes * 1.02, "low": closes * 0.98,
            "close": closes, "volume": np.full(len(dates), 2_000_000.0), "raw_close": closes,
        })
        f = screen._features(df)
        days = screen._Days(date(2026, 11, 20))
        spy_ret = pd.Series(0.0, index=pd.to_datetime(dates))
        ca = meridian.corporate_actions(["DEAD"], date(2026, 11, 20), forward_days=0)["DEAD"]
        self.assertIsNone(screen_v8._symbol_candidate(
            "DEAD", f, "SPY", {"corr_60d": 0.5, "beta_60d": 1.0}, spy_ret, 0.0, {}, days, None, {}, corp_action=ca,
        ))

    def test_disabled_flag_gracefully_returns_empty(self):
        with mock.patch.dict(os.environ, {"FR_MERIDIAN_OFF": "1"}):
            self.assertEqual(meridian.fundamental_card("ACME", "2026-11-20"), {})
            self.assertEqual(meridian.corporate_actions(["DEAD"], "2026-11-20"), {})
            self.assertEqual(meridian.format_credit_markdown("2026-11-20"), "")

    def test_quant_lab_clustered_stats_computes_net_bps_and_t_stat(self):
        # 20 distinct calendar dates with consistent +100 bps raw return (80 bps net of 20bp cost)
        rows = []
        for i in range(20):
            d = pd.Timestamp("2025-01-02") + pd.Timedelta(days=i)
            for j in range(3):
                rows.append({"date": d, "ret": 0.010 + (j - 1) * 0.002 + (0.001 if i % 2 else -0.001)})
        st = quant_lab.clustered_stats(pd.DataFrame(rows), "ret", cost_bps=20.0)
        self.assertEqual(st["n"], 60)
        self.assertEqual(st["dates"], 20)
        self.assertAlmostEqual(st["net_bps"], 80.0, places=0)
        self.assertGreater(st["t_clust"], 10.0)

    def test_packets_build_injects_credit_regime_and_stock_financial_profile_without_edgar(self):
        screen_doc = {
            "session": "2026-11-20",
            "as_of": "2026-11-20",
            "candidates": [{"name": "ACME", "kind": "stock"}],
        }
        with mock.patch("factor_rotation.edgar.ticker_ciks", return_value={}):
            res = packets.build(
                "morning",
                screen_doc=screen_doc,
                now=datetime(2026, 11, 20, 10, 0, tzinfo=NY),
                root=self.root / "packets",
                quotes_fn=lambda syms: [{"symbol": "SPY", "price": 700.0, "change_pct": 0.0, "phase": "regular"}],
                rss_fn=lambda: [],
            )
        self.assertEqual(res["count"], 1)
        mkt = Path(res["market"]).read_text()
        self.assertIn("Credit Spreads & Volatility Term Structure", mkt)
        self.assertIn("HY OAS", mkt)
        stk = Path(res["packets"]["ACME"]).read_text()
        self.assertIn("$1.20B", stk)
        self.assertIn("424B5", stk)
        self.assertIn("material_weakness:new", stk)
        self.assertNotIn("borrow", stk.lower())

    def test_features_extract_meridian_features_strictly_pit(self):
        as_of = datetime(2026, 11, 20, 12, 0, tzinfo=NY)
        cr = meridian.credit_regime(as_of)
        mf = features.extract_meridian_features("ACME", as_of, credit_reg=cr)
        self.assertAlmostEqual(mf["meridian_share_dilution_yoy"], 0.20, places=3)
        self.assertEqual(mf["meridian_has_takedown_30d"], 1.0)
        self.assertEqual(mf["meridian_has_distress_30d"], 1.0)
        self.assertAlmostEqual(mf["meridian_rev_breadth_4w"], -0.60, places=3)
        self.assertAlmostEqual(mf["meridian_borrow_fee_chg_5d"], 3.0, places=3)
        self.assertAlmostEqual(mf["meridian_finra_dtc"], 6.2, places=2)
        self.assertAlmostEqual(mf["meridian_vix_vxv_ratio"], 1.1, places=2)


if __name__ == "__main__":
    unittest.main()
