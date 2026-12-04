"""Unit tests for the 5-Year Decoupled Screener Policy Lab (`screen_lab.py`)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import passes, screen_delta, screen_lab
from factor_rotation.paper import jury


class TestScreenLab(unittest.TestCase):
    def _synthetic_ledger(self) -> pd.DataFrame:
        rng = np.random.default_rng(42)
        dates = pd.bdate_range("2022-01-03", periods=40)
        rows = []
        for dt in dates:
            for i in range(12):
                sym = f"SYM{i}"
                is_good = i < 4
                setup = "resid_shock" if is_good else ("breakout" if i < 8 else "edgar_6k")
                otc = 0.03 if is_good else -0.025
                hdg_bp = float(rng.normal(220.0 if is_good else -60.0, 120.0))
                rows.append({
                    "date": dt,
                    "year": int(dt.year),
                    "symbol": sym,
                    "setup": setup,
                    "direction": "long",
                    "in_v6_universe": i >= 2,  # SYM0, SYM1 sit in the non-S&P donut hole
                    "market_cap": 5e9 if is_good else 9e10,
                    "usd_vol_20d": 50e6,
                    "hedge_etf": f"ETF{i % 4}",
                    "hedge_corr": 0.65,
                    "hedge_beta": 1.0,
                    "ret_1d": 0.06 if is_good else 0.02,
                    "resid_ret_1d": 0.05 if is_good else 0.01,
                    "resid_atr": 2.4 if is_good else 0.9,
                    "raw_atr_move": 2.2 if is_good else 1.0,
                    "gap_pct": 0.02,
                    "open_to_close_ret": otc,
                    "otc_aligned": otc,
                    "close_pos": 0.85 if is_good else 0.25,
                    "vol_ratio": 3.0 if is_good else 1.5,
                    "atr_pct": 0.04 if is_good else 0.02,
                    "atr_pctl_60d": 20.0 if is_good else 92.0,
                    "dist20_atr": 1.0,
                    "rsi_14": 58.0,
                    "ret_5d_pre_vs_hedge": 0.01 if is_good else 0.12,
                    "ret_5d_pre_aligned": 0.01 if is_good else 0.12,
                    "tightness": 0.7,
                    "trend": "up",
                    "edgar_items": "",
                    "outright_5d_bps": hdg_bp,
                    "hedged_5d_bps": hdg_bp,
                    "plan_5d_bps": hdg_bp,
                    "plan_r": hdg_bp / 500.0,
                    "mfe_5d_bps": max(hdg_bp, 100.0),
                    "mae_5d_bps": min(hdg_bp, -100.0),
                    "stopped": hdg_bp < -500.0,
                })
        return pd.DataFrame(rows)

    def test_tournament_ranks_confirmed_resid_shock_above_v6(self):
        ledger = self._synthetic_ledger()
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "event_ledger.parquet"
            rp = Path(tmp) / "results.json"
            ledger.to_parquet(lp, index=False)
            pols = [
                screen_lab.Policy(
                    name="v6_baseline", description="base",
                    doors=("edgar_6k", "breakout", "resid_shock"),
                    tiers={"edgar_6k": 1, "breakout": 2, "resid_shock": 3},
                    rank_mode="sha256", max_total=4, default_setup_cap=4, universe_mode="current_v6",
                ),
                screen_lab.Policy(
                    name="resid_confirmed", description="resid",
                    doors=("resid_shock",), tiers={"resid_shock": 1},
                    rank_mode="quant_v7", max_total=4, max_per_hedge=2,
                    require_otc_confirm=True, require_no_chase=True, universe_mode="all",
                ),
            ]
            rep = screen_lab.run_tournament(lp, policies=pols, save_path=rp)
            self.assertTrue(rp.exists())
            lb = {r["name"]: r for r in rep["leaderboard"]}
            self.assertGreater(lb["resid_confirmed"]["proxy_top3_bp"], lb["v6_baseline"]["proxy_top3_bp"])
            self.assertGreater(lb["resid_confirmed"]["paired_delta_bp"], 100.0)
            self.assertTrue(lb["resid_confirmed"]["passes_gate"])
            table = screen_lab.format_report(rep)
            self.assertIn("resid_confirmed", table)
            self.assertIn("PASS", table)

    def test_causal_hedge_zero_lookahead(self):
        rng = np.random.default_rng(7)
        n = 100
        h = rng.normal(0, 0.01, size=(n, 2))
        y = 1.2 * h[:, 1] + rng.normal(0, 0.002, size=n)
        idx, corr, beta = screen_lab._causal_best_hedge(y, h, ["SPY", "XLK"], rebal_step=10, lookback=40)
        # After lookback, should lock onto ETF 1 (XLK) with high correlation and beta ~1.2
        self.assertTrue(np.all(idx[40:] == 1))
        self.assertGreater(float(np.nanmean(corr[40:])), 0.90)
        self.assertAlmostEqual(float(np.nanmean(beta[40:])), 1.2, delta=0.15)

    def test_delta_superpool_excludes_live_and_uses_live_quotes(self):
        snap = pd.DataFrame([
            {
                "symbol": "LIVE1", "setup": "resid_shock", "direction": "long", "in_v6_universe": True,
                "market_cap": 3e9, "usd_vol_20d": 50e6, "hedge_etf": "XLK", "hedge_corr": 0.65,
                "mark_price": 100.0, "hedge_price": 200.0, "ret_1d": 0.07, "resid_ret_1d": 0.06,
                "resid_atr": 2.6, "raw_atr_move": 2.4, "gap_pct": 0.01, "open_to_close_ret": 0.02,
                "otc_aligned": 0.02, "close_pos": 0.8, "vol_ratio": 3.0, "atr_pct": 0.04,
                "atr_pctl_60d": 25.0, "dist20_atr": 1.0, "rsi_14": 55.0, "ret_5d_pre_vs_hedge": 0.0,
                "ret_5d_pre_aligned": 0.0, "tightness": 0.6, "trend": "up", "edgar_items": "",
            },
            {
                "symbol": "DONUT1", "setup": "resid_shock", "direction": "long", "in_v6_universe": False,
                "market_cap": 4e9, "usd_vol_20d": 60e6, "hedge_etf": "XLI", "hedge_corr": 0.60,
                "mark_price": 50.0, "hedge_price": 130.0, "ret_1d": 0.08, "resid_ret_1d": 0.07,
                "resid_atr": 2.8, "raw_atr_move": 2.5, "gap_pct": 0.01, "open_to_close_ret": 0.03,
                "otc_aligned": 0.03, "close_pos": 0.85, "vol_ratio": 3.5, "atr_pct": 0.045,
                "atr_pctl_60d": 20.0, "dist20_atr": 1.2, "rsi_14": 58.0, "ret_5d_pre_vs_hedge": -0.02,
                "ret_5d_pre_aligned": -0.02, "tightness": 0.7, "trend": "up", "edgar_items": "",
            },
            {
                "symbol": "DONUT2", "setup": "earnings_report", "direction": "short", "in_v6_universe": False,
                "market_cap": 2e9, "usd_vol_20d": 40e6, "hedge_etf": "XLF", "hedge_corr": 0.55,
                "mark_price": 25.0, "hedge_price": 45.0, "ret_1d": -0.09, "resid_ret_1d": -0.08,
                "resid_atr": 2.9, "raw_atr_move": 2.7, "gap_pct": -0.05, "open_to_close_ret": -0.02,
                "otc_aligned": 0.02, "close_pos": 0.15, "vol_ratio": 4.0, "atr_pct": 0.05,
                "atr_pctl_60d": 35.0, "dist20_atr": -1.5, "rsi_14": 38.0, "ret_5d_pre_vs_hedge": 0.03,
                "ret_5d_pre_aligned": -0.03, "tightness": 0.5, "trend": "down", "edgar_items": "",
            },
        ])
        with tempfile.TemporaryDirectory() as tmp:
            jroot = Path(tmp)
            live_dir = jroot / "screens" / "live"
            live_dir.mkdir(parents=True)
            (live_dir / "2026-12-03-morning.json").write_text(json.dumps({
                "candidates": [{"name": "LIVE1", "kind": "stock", "setup": "resid_shock", "direction": "long"}]
            }))
            fake_quotes = lambda syms: [
                {"name": s, "last": 51.25 if s == "DONUT1" else (24.50 if s == "DONUT2" else 131.0)}
                for s in syms
            ]
            res = screen_delta.record_delta(
                "2026-12-03", "morning",
                max_delta=5, archive_options=False,
                journal_root=jroot, snapshot_df=snap, quote_fetcher=fake_quotes,
            )
            self.assertEqual(res["live_count"], 1)
            self.assertNotIn("LIVE1", res["delta_symbols"])
            self.assertIn("DONUT1", res["delta_symbols"])
            self.assertIn("DONUT2", res["delta_symbols"])
            self.assertEqual(res["donut_hole_count"], 2)
            doc = json.loads(Path(res["path"]).read_text())
            by_sym = {d["symbol"]: d for d in doc["delta"]}
            self.assertEqual(by_sym["DONUT1"]["mark_price"], 51.25)
            self.assertEqual(by_sym["DONUT1"]["mark_source"], "live_quote")
            self.assertEqual(by_sym["DONUT2"]["mark_price"], 24.5)

    def test_v8_jury_unanimous_consensus_and_prefilter(self):
        fake_screen = {
            "session": "2026-12-03",
            "pass": "morning",
            "candidates": [
                {"name": "AAA", "kind": "stock", "setup": "earnings_report", "direction": "long",
                 "hedge": "XLK", "hedge_fit": {"corr_60d": 0.70}, "atr_pct": 0.04},
                {"name": "BBB", "kind": "stock", "setup": "breakout", "direction": "long",
                 "hedge": "XLI", "hedge_fit": {"corr_60d": 0.30}, "atr_pct": 0.03},
                {"name": "CCC", "kind": "stock", "setup": "resid_shock", "direction": "short",
                 "hedge": "XLF", "hedge_fit": {"corr_60d": 0.62}, "atr_pct": 0.04},
            ],
        }
        fake_blocks = [("AAA", "block AAA"), ("BBB", "block BBB"), ("CCC", "block CCC")]

        # Deterministic runner: AAA gets 3/3 takes, BBB gets 3/3 takes (but is pure breakout -> filtered in full),
        # CCC gets 2/3 takes (passes in both raw & full because not unanimous 3/3).
        call_idx = {"n": 0}

        def fake_runner(prompt, *, model, effort, timeout):
            self.assertEqual(model, "claude-sonnet-5-5")
            self.assertEqual(effort, "medium")
            is_reverse = prompt.find("block CCC") < prompt.find("block AAA")
            props = [
                {"candidate": "AAA", "decision": "take", "p_win": 72, "reason": "clean beat", "hedge": None},
                {"candidate": "BBB", "decision": "take", "p_win": 65, "reason": "chart break", "hedge": "XLI"},
                {"candidate": "CCC", "decision": "pass" if is_reverse else "take", "p_win": 55, "reason": "split vote", "hedge": "XLF"},
            ]
            call_idx["n"] += 1
            return {"text": json.dumps({"summary": "ok", "proposals": props}), "cost_usd": 0.24}

        with tempfile.TemporaryDirectory() as tmp:
            jroot = Path(tmp) / "journal"
            rroot = Path(tmp) / "replays"
            (jroot / "screens" / "live").mkdir(parents=True)
            (jroot / "screens" / "live" / "2026-12-03-morning.json").write_text(json.dumps(fake_screen))
            with mock.patch.object(jury.replay, "_repo_journal", return_value=jroot), \
                 mock.patch.object(jury.replay, "build_dossier_parts", return_value=("HEADER", fake_blocks, {})), \
                 mock.patch.object(jury, "_load_micro", return_value={}):
                out = jury.run_shadow_jury("2026-12-03", "morning", root=rroot, runner=fake_runner)

            self.assertEqual(call_idx["n"], 3)
            self.assertEqual({t["name"] for t in out["jury_takes"]}, {"AAA", "BBB"})
            self.assertEqual({t["name"] for t in out["full_takes"]}, {"AAA"})
            # In v8_jury_full, AAA gets force-hedged to XLK because corr_60d=0.70 >= 0.45
            self.assertEqual(out["full_takes"][0]["hedge"], "XLK")
            self.assertTrue(Path(out["jury_path"]).exists())
            self.assertTrue(Path(out["full_path"]).exists())

    def test_live_passes_disallow_delta_directories(self):
        self.assertIn("Read(**/screens/delta/**)", passes.DISALLOWED)
        self.assertIn("Read(**/research/delta/**)", passes.DISALLOWED)

    def test_research_delta_matches_live_agent_schema_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            jroot = Path(tmp) / "journal"
            proot = Path(tmp) / "packets"
            ddir = jroot / "screens" / "delta"
            ddir.mkdir(parents=True)
            (ddir / "2026-12-03-morning.json").write_text(json.dumps({
                "session": "2026-12-03",
                "pass": "morning",
                "delta": [
                    {"symbol": "OKTA", "setup": "earnings_report", "direction": "long", "hedge_etf": "CIBR",
                     "mark_price": 232.17, "ret_1d": 0.08, "resid_atr": 2.4, "vol_ratio": 3.1, "atr_pct": 0.04, "market_cap": 35e9},
                    {"symbol": "CBRL", "setup": "earnings_report", "direction": "short", "hedge_etf": "XRT",
                     "mark_price": 72.26, "ret_1d": -0.09, "resid_atr": 2.6, "vol_ratio": 4.2, "atr_pct": 0.05, "market_cap": 1.7e9},
                ],
            }))
            calls: list[str] = []

            def fake_agent(brief, *, packet_dir, model, effort):
                self.assertEqual(model, "claude-sonnet-5-5")
                self.assertEqual(effort, "medium")
                sym = brief.splitlines()[0].split(":", 1)[1].strip()
                calls.append(sym)
                return {"report": f"Full story for {sym}.", "cost_usd": 0.04, "turns": 5, "seconds": 12.0}

            res1 = screen_delta.research_delta(
                "2026-12-03", "morning",
                journal_root=jroot, packet_root=proot, agent_runner=fake_agent,
            )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["researched"], 2)
            self.assertEqual(set(calls), {"OKTA", "CBRL"})
            saved = json.loads(Path(res1["path"]).read_text())
            self.assertEqual(saved["session"], "2026-12-03")
            self.assertEqual(saved["pass"], "morning")
            agents = saved["runs"][0]["agents"]
            self.assertEqual([a["names"][0] for a in agents], ["OKTA", "CBRL"])
            self.assertEqual(agents[0]["report"], "Full story for OKTA.")

            # Second call is idempotent: skips cached symbols cleanly at $0 cost
            res2 = screen_delta.research_delta(
                "2026-12-03", "morning",
                journal_root=jroot, packet_root=proot, agent_runner=fake_agent,
            )
            self.assertEqual(res2["researched"], 0)
            self.assertEqual(res2["cached"], 2)
            self.assertEqual(len(calls), 2)

    def test_space_tickers_roundtrip_in_bars_matrix_and_score_deltas(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "bars_daily"
            ddir = root / "delta"
            bdir.mkdir()
            ddir.mkdir()
            dates = pd.bdate_range("2026-06-01", periods=90)
            for fname, px in (("symbol=SPY.parquet", 500.0), ("symbol=BF_B.parquet", 30.0)):
                df = pd.DataFrame({
                    "date": dates,
                    "open": px,
                    "high": px * 1.01,
                    "low": px * 0.99,
                    "close": [px * (1.0 + 0.002 * i) for i in range(len(dates))],
                    "volume": 1_000_000.0,
                })
                df.to_parquet(bdir / fname)

            sess = dates[-10].date().isoformat()
            (ddir / f"{sess}-night.json").write_text(json.dumps({
                "session": sess,
                "pass": "night",
                "delta": [{
                    "symbol": "BF B", "setup": "earnings_report", "direction": "long",
                    "in_v6_universe": True, "hedge_etf": "SPY",
                    "mark_price": 30.0, "hedge_price": 500.0,
                }],
            }))
            with patch.object(screen_lab, "BARS_DIR", bdir), \
                    patch.object(screen_delta, "DELTA_SCREENS_DIR", ddir):
                _, frames = screen_lab._load_bars_matrix(min_rows=80)
                self.assertIn("BF B", frames)
                self.assertNotIn("BF_B", frames)
                scored = screen_delta.score_deltas()
            self.assertEqual(scored["scored"], 1)
            self.assertEqual(scored["rows"][0]["symbol"], "BF B")


if __name__ == "__main__":
    unittest.main()
