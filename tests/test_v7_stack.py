"""Unit tests for the full v7 stack:
  - Asymmetric 2-Stage Desk (Sonnet chunk1 -> Fable Stage-2 PM) + calibrated_flat + --options + run_shadow
  - Code-owned v7 execution rules (close-only stops + intraday catastrophe stop + 5d peak horizon)
  - Point-in-time options IV/skew/flow archiver (paper/options.py)
  - Stage-0 filing & event triage (paper/triage.py)
  - v7 Smart Hit-List, Quant Pre-Ranker, Dynamic Catalyst-First Sizing, and New High-Alpha Doors (paper/screen_v7.py)
  - SEC EDGAR 424B5 forced-flow offering door (edgar.fetch_offerings)
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from factor_rotation import edgar, journal
from factor_rotation.config import NY
from factor_rotation.paper import learn, options, replay, rules, screen_v7, side, triage


class TestV7ExecutionRules(unittest.TestCase):
    def test_v7_plan_bounds_and_close_only_flag(self):
        quiet = rules.v7_plan({"kind": "stock", "setup": "live_move", "numbers": {"atr_pct": 0.01}})
        self.assertEqual(quiet["horizon_days"], 5)
        self.assertEqual(quiet["stop"]["spread_pct"], -2.5)
        self.assertTrue(quiet["stop"]["close_only"])
        self.assertEqual(quiet["stop"]["catastrophe_pct"], -10.0)

        wild = rules.v7_plan({"kind": "stock", "setup": "earnings_gap_held", "numbers": {"atr_pct": 0.09}})
        self.assertEqual(wild["stop"]["spread_pct"], -6.0)

    def test_learn_close_only_ignores_normal_intraday_dip_but_honors_catastrophe(self):
        days = [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25)]
        px = pd.DataFrame([
            {"symbol": "AAA", "date": pd.Timestamp(d), "close": c, "raw_close": c}
            for d, c in zip(days, [100.0, 102.0, 105.0])
        ] + [
            {"symbol": "SPY", "date": pd.Timestamp(d), "close": 500.0, "raw_close": 500.0}
            for d in days
        ])
        # Intraday 5m bar dips to 95 (-5%) at 10:00 AM on 11-24, then closes at 102 (+2%)
        idx = pd.DatetimeIndex([
            datetime(2026, 11, 24, 9, 55, tzinfo=NY),
            datetime(2026, 11, 24, 15, 55, tzinfo=NY),
        ])
        ix_dip = {"AAA": pd.Series([95.0, 102.0], index=idx)}
        ix_crash = {"AAA": pd.Series([88.0, 102.0], index=idx)}  # -12% intraday crash > -10% catastrophe
        prop = {
            "session": "2026-11-24",
            "pass": "night",
            "long": ["AAA"],
            "short": [],
            "plan": {"horizon_days": 2, "stop": {"spread_pct": -3.5, "close_only": True, "catastrophe_pct": -10.0}},
        }
        marks = {"at": "2026-11-23T20:00:00-05:00", "prices": {"AAA": 100.0, "SPY": 500.0}}

        with patch.object(journal, "_bars_settled", return_value=True):
            # -5% intraday dip does NOT stop out close-only -3.5% stop; finishes +500bp at time limit
            r1 = learn._mark_outcome(prop, px, ix_dip, today=date(2026, 12, 2), marks=marks)
            self.assertEqual(r1["status"], "time")
            self.assertAlmostEqual(r1["bps"], 500.0, places=1)

            # -12% intraday crash DOES trigger the -10% catastrophe stop
            r2 = learn._mark_outcome(prop, px, ix_crash, today=date(2026, 12, 2), marks=marks)
            self.assertEqual(r2["status"], "stopped")
            self.assertIn("catastrophe", r2["note"])


class TestOptionsArchiver(unittest.TestCase):
    def test_summarize_chain_and_format_line(self):
        calls = pd.DataFrame([
            {"strike": 100.0, "impliedVolatility": 0.40, "volume": 1500, "openInterest": 2000},
            {"strike": 105.0, "impliedVolatility": 0.36, "volume": 1000, "openInterest": 1000},
        ])
        puts = pd.DataFrame([
            {"strike": 100.0, "impliedVolatility": 0.42, "volume": 1200, "openInterest": 2000},
            {"strike": 95.0, "impliedVolatility": 0.48, "volume": 800, "openInterest": 1000},
        ])
        facts = options.summarize_chain(calls, puts, spot=100.0, rv20=0.30, expiry="2027-01-15", dte=30)
        self.assertAlmostEqual(facts["iv_30d"], 0.41, places=3)
        self.assertAlmostEqual(facts["iv_rv_ratio"], 0.41 / 0.30, places=2)
        self.assertAlmostEqual(facts["put_call_skew"], 0.12, places=3)
        self.assertEqual(facts["total_opt_vol"], 4500)
        self.assertAlmostEqual(facts["vol_oi_ratio"], 0.75, places=3)
        line = options.format_options_line(facts)
        self.assertIn("30d IV 41%", line)
        self.assertIn("UNUSUAL", line)

    def test_record_writes_session_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = pd.DataFrame([{"strike": 50.0, "impliedVolatility": 0.35, "volume": 500, "openInterest": 1000}])
            puts = pd.DataFrame([{"strike": 50.0, "impliedVolatility": 0.37, "volume": 400, "openInterest": 1000}])

            class FakeTicker:
                options = ["2026-12-31"]
                fast_info = {"lastPrice": 50.0}
                def option_chain(self, exp):
                    return SimpleNamespace(calls=calls, puts=puts)

            with patch.object(options.proposals, "root", return_value=root), \
                 patch.object(options, "_rv20", return_value=(50.0, 0.30)):
                res = options.record(date(2026, 12, 3), symbols=["AAA"], pause=0.0, ticker_factory=lambda s: FakeTicker())
            self.assertEqual(res["pulled"], 1)
            saved = json.loads((root / "options" / "2026-12-03.json").read_text())
            self.assertIn("AAA", saved["symbols"])
            self.assertAlmostEqual(saved["symbols"]["AAA"]["facts"]["iv_30d"], 0.36, places=2)

    def test_per_pass_term_structure_and_live_spot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Main 30d chain centered on LIVE spot 110 (not stale _rv20 close 100!)
            main_calls = pd.DataFrame([{"strike": 110.0, "bid": 4.8, "ask": 5.2, "impliedVolatility": 0.40, "volume": 500, "openInterest": 1000}])
            main_puts = pd.DataFrame([{"strike": 110.0, "bid": 4.9, "ask": 5.1, "impliedVolatility": 0.40, "volume": 400, "openInterest": 1000}])
            front_calls = pd.DataFrame([{"strike": 110.0, "bid": 2.9, "ask": 3.1, "impliedVolatility": 0.56, "volume": 2000, "openInterest": 1500}])
            front_puts = pd.DataFrame([{"strike": 110.0, "bid": 2.9, "ask": 3.1, "impliedVolatility": 0.56, "volume": 1500, "openInterest": 1500}])

            class FakeTicker:
                options = ["2026-12-11", "2027-01-15"]
                fast_info = {"lastPrice": 110.0}
                def option_chain(self, exp):
                    if exp == "2026-12-11":
                        return SimpleNamespace(calls=front_calls, puts=front_puts)
                    return SimpleNamespace(calls=main_calls, puts=main_puts)

            with patch.object(options.proposals, "root", return_value=root), \
                 patch.object(options, "_rv20", return_value=(100.0, 0.30)):
                r_morn = options.record(date(2026, 12, 3), slot="morning", symbols=["AAA"], pause=0.0, ticker_factory=lambda s: FakeTicker())
                r_mid = options.record(date(2026, 12, 3), slot="midday", symbols=["AAA"], pause=0.0, ticker_factory=lambda s: FakeTicker())
            self.assertEqual(r_morn["pulled"], 1)
            self.assertEqual(r_mid["pulled"], 1)  # midday is NOT skipped by morning!
            morn_doc = json.loads((root / "options" / "2026-12-03-morning.json").read_text())
            facts = morn_doc["symbols"]["AAA"]["facts"]
            self.assertEqual(facts["spot"], 110.0)
            self.assertAlmostEqual(facts["iv_30d"], 0.40, places=3)
            self.assertAlmostEqual(facts["iv_front"], 0.56, places=3)
            self.assertAlmostEqual(facts["term_slope"], 1.40, places=2)
            self.assertEqual(facts["front_opt_vol"], 3500)
            self.assertEqual(facts["all_opt_vol"], 4400)
            self.assertAlmostEqual(facts["atm_spread_pct"], 6.0, places=1)
            line = options.format_options_line(facts)
            self.assertIn("term 1.40x (backw)", line)
            # load(day, slot="morning") finds per-pass file; load(day) falls back to daily rollup
            with patch.object(options.proposals, "root", return_value=root):
                self.assertEqual(options.load(date(2026, 12, 3), slot="morning")["pass"], "morning")
                self.assertIn("AAA", options.load(date(2026, 12, 3))["symbols"])


class TestStage0TriageAndScreenV7(unittest.TestCase):
    def test_prefilter_drops_hard_to_borrow_and_exhausted_chase(self):
        cands = [
            {"name": "HTB", "kind": "stock", "setup": "breakdown", "direction": "short"},
            {"name": "CHASE", "kind": "stock", "setup": "breakout", "direction": "long", "hedge": "XLK"},
            {"name": "CLEAN", "kind": "stock", "setup": "edgar_8k_catalyst", "direction": "long", "hedge": "XLK"},
        ]
        side_syms = {"HTB": {"facts": {"borrow_fee": 45.0}}}

        def fake_regime(sym, sess):
            if sym == "CHASE":
                return "60d ATR pctl 95% (elevated), ATR 3.0%/d, -1.0% from 52w high"
            return "60d ATR pctl 20% (coiled), ATR 2.5%/d, -2.0% from 52w high"

        def fake_peer(sym, hedge, sess):
            if sym == "CHASE":
                return "pre-run 5d +12.0% / 20d +20.0%, vs XLK: +9.0% (5d)"
            return "pre-run 5d +1.0% / 20d +2.0%, vs XLK: +0.5% (5d)"

        with patch.object(replay, "_format_regime_facts", side_effect=fake_regime), \
             patch.object(replay, "_format_peer_facts", side_effect=fake_peer):
            kept, dropped = triage.deterministic_prefilter(cands, "2026-12-03", side_syms=side_syms)
        self.assertEqual([c["name"] for c in kept], ["CLEAN"])
        self.assertEqual({d["candidate"] for d in dropped}, {"HTB", "CHASE"})

    def test_triage_hits_calls_runner_and_filters(self):
        cands = [
            {"name": "REAL", "kind": "stock", "setup": "edgar_8k_catalyst", "direction": "long", "screen_tier": 1, "why": "8-K 2.01 acquisition"},
            {"name": "NOISE", "kind": "stock", "setup": "breakout", "direction": "long", "screen_tier": 4, "why": "random chart move"},
        ]

        def fake_runner(prompt, **kwargs):
            return {
                "text": json.dumps({
                    "triage": [
                        {"candidate": "REAL", "keep": True, "priority": 5, "catalyst_real": True, "already_priced_in": False, "why": "accretive deal"},
                        {"candidate": "NOISE", "keep": False, "priority": 1, "catalyst_real": False, "already_priced_in": True, "why": "boilerplate"},
                    ]
                }),
                "cost_usd": 0.08,
            }

        with patch.object(replay, "_format_market_tape", return_value=""), \
             patch.object(replay, "_format_regime_facts", return_value=""), \
             patch.object(replay, "_format_peer_facts", return_value=""), \
             patch.object(replay, "_format_edgar_facts", return_value=""), \
             patch.object(side, "load", return_value=None), \
             patch.object(options, "load", return_value=None):
            res = triage.triage_hits(cands, "2026-12-03", "night", runner=fake_runner)
        self.assertEqual([c["name"] for c in res["kept"]], ["REAL"])
        self.assertEqual(len(res["triage_dropped"]), 1)
        self.assertAlmostEqual(res["cost_usd"], 0.08)

    def test_screen_v7_doors_deadweight_drop_and_chart_cap(self):
        payload = {
            "session": "2026-12-03",
            "slot": "night",
            "as_of": "2026-12-02",
            "candidates": [
                {"name": "SQZ", "kind": "stock", "setup": "earnings_gap_held", "direction": "long", "why": "beat", "numbers": {"atr_pct": 0.03}},
                {"name": "OFFER", "kind": "stock", "setup": "breakdown", "direction": "short", "why": "drop", "numbers": {"ret_1d": -0.09, "atr_pct": 0.03}},
                {"name": "DEAD_BASKET", "kind": "basket", "setup": "basket_big_move", "direction": "long", "why": "noisy"},
                {"name": "DEAD_STRETCH", "kind": "stock", "setup": "stretched", "direction": "short", "why": "rsi"},
                *[{"name": f"CH{i}", "kind": "stock", "setup": "breakout", "direction": "long", "why": "chart"} for i in range(7)],
            ],
        }
        side_doc = {"symbols": {"SQZ": {"facts": {"short_pct_float": 0.18, "short_days_to_cover": 6.5}}}}
        offerings = {"OFFER": [{"setup": "edgar_offering", "why": "filed 424B5 prospectus supplement on 2026-12-02"}]}

        with patch.object(side, "load", return_value=side_doc), \
             patch.object(options, "load", return_value=None), \
             patch.object(edgar, "fetch_offerings", return_value=offerings), \
             patch.object(replay, "_format_regime_facts", return_value="60d ATR pctl 20% (coiled), ATR 3.0%/d"), \
             patch.object(replay, "_format_peer_facts", return_value="pre-run 5d +1.0% / 20d +2.0%"):
            out = screen_v7.rerank_v7(payload, max_chart_filler=3, fetch_offerings=True)

        names = [c["name"] for c in out["candidates"]]
        by_nm = {c["name"]: c for c in out["candidates"]}
        # Deadweight dropped completely; chart filler capped at 3; SQZ & OFFER upgraded to Tier 1
        self.assertNotIn("DEAD_BASKET", names)
        self.assertNotIn("DEAD_STRETCH", names)
        self.assertEqual(by_nm["SQZ"]["setup"], "squeeze_catalyst")
        self.assertEqual(by_nm["SQZ"]["v7_tier"], 1)
        self.assertEqual(by_nm["OFFER"]["setup"], "edgar_offering")
        self.assertEqual(by_nm["OFFER"]["direction"], "long")
        self.assertEqual(out["v7_meta"]["chart_filler_used"], 3)
        self.assertEqual(len(names), 5)  # 2 Tier-1 catalysts + 3 chart filler (no dead-day padding!)

    def test_edgar_fetch_offerings_parses_424b5(self):
        def fake_fetch(url):
            if "company_tickers" in url:
                return json.dumps({"0": {"ticker": "AAA", "cik_str": 12345}}).encode()
            return json.dumps({
                "hits": {
                    "total": {"value": 1},
                    "hits": [{
                        "_id": "0001-26-0001:d424b5.htm",
                        "_source": {"sequence": 1, "form": "424B5", "ciks": ["0000012345"], "adsh": "0001-26-0001", "file_date": "2026-12-02"},
                    }],
                }
            }).encode()

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(edgar, "_cache_dir", return_value=Path(tmp)):
                res = edgar.fetch_offerings(["AAA"], date(2026, 12, 2), fetcher=fake_fetch)
        self.assertIn("AAA", res)
        self.assertEqual(res["AAA"][0]["setup"], "edgar_offering")
        self.assertEqual(res["AAA"][0]["form"], "424B5")


class TestAsymmetricTwoStageDesk(unittest.TestCase):
    def test_stage2_uses_override_model_and_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "journal"
            (jdir / "screens" / "live").mkdir(parents=True)
            (jdir / "research" / "agents").mkdir(parents=True)
            sc = {
                "session": "2026-11-18", "slot": "night", "as_of": "2026-11-17", "phase": "post",
                "prices_at": "2026-11-17T20:00:00-05:00", "spy_ret_1d": 0.002,
                "candidates": [
                    {"name": "AAA", "kind": "stock", "setup": "edgar_8k_catalyst", "direction": "long", "hedge": "SPY",
                     "why": "contract win", "chart": "tight", "numbers": {"atr_pct": 0.03}},
                    {"name": "BBB", "kind": "stock", "setup": "breakout", "direction": "long", "hedge": "SPY",
                     "why": "breakout", "chart": "ok", "numbers": {"atr_pct": 0.03}},
                ],
            }
            (jdir / "screens" / "live" / "2026-11-18-night.json").write_text(json.dumps(sc))
            (jdir / "research" / "agents" / "2026-11-18-night.json").write_text(json.dumps({
                "runs": [{"agents": [
                    {"names": ["AAA"], "model": "sonnet", "report": "AAA won major contract."},
                    {"names": ["BBB"], "model": "sonnet", "report": "BBB broke out."},
                ]}]
            }))

            model_calls = []

            def fake_runner(prompt, *, model, effort, timeout):
                model_calls.append((model, effort))
                if "Stage 1: Independent Batch" in prompt:
                    cand = "AAA" if "`AAA`" in prompt else "BBB"
                    return {
                        "text": json.dumps({
                            "evaluations": [{
                                "candidate": cand, "decision": "take" if cand == "AAA" else "pass",
                                "conviction": 3 if cand == "AAA" else 2, "p_win": 60 if cand == "AAA" else 44,
                                "reason": f"{cand} summary", "card": f"{cand} concise card.",
                                "reasoning": {"what_changed": "a", "story": "b", "chart": "c", "coming": "d", "case_against": "e"},
                                "wrong_if": "cancel", "hedge_why": "SPY hedge",
                                "plan": {"horizon_days": 5, "stop": {"spread_pct": -4.5}},
                            }]
                        }),
                        "cost_usd": 0.03,
                    }
                return {
                    "text": json.dumps({
                        "summary": "PM final read",
                        "proposals": [
                            {"candidate": "AAA", "rank": 1, "decision": "take", "conviction": 3, "p_win": 60, "reason": "best"},
                            {"candidate": "BBB", "rank": 2, "decision": "pass", "conviction": 2, "p_win": 44, "reason": "weak"},
                        ],
                    }),
                    "cost_usd": 0.09,
                }

            with patch.object(replay, "_repo_journal", return_value=jdir):
                res = replay.judge_pass(
                    "2026-11-18", "night",
                    rubric=replay.VARIANTS["calibrated_flat"]["rubric"],
                    model="claude-sonnet-5-5", effort="medium",
                    stage2_model="claude-fable-5-2", stage2_effort="high",
                    chunk_size=1, compact=True, single_report=True,
                    runner=fake_runner,
                )

            self.assertTrue(res["ok"], msg=res.get("error"))
            self.assertEqual(res["stage2_model"], "claude-fable-5-2")
            self.assertEqual(res["stage2_effort"], "high")
            # 2 Stage-1 calls on Sonnet medium, 1 Stage-2 PM call on Fable high!
            self.assertEqual(model_calls.count(("claude-sonnet-5-5", "medium")), 2)
            self.assertEqual(model_calls[-1], ("claude-fable-5-2", "high"))

    def test_judge_live_pass_produces_valid_propose_draft(self):
        """End-to-end check: `replay.judge_live_pass` writes a draft that `proposals._proposal` accepts cleanly."""
        from factor_rotation.paper import proposals

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "journal"
            (jdir / "screens" / "live").mkdir(parents=True)
            (jdir / "research" / "agents").mkdir(parents=True)
            out_draft = Path(tmp) / "morning-judged.json"
            sc = {
                "session": "2026-12-03", "slot": "morning", "as_of": "2026-12-02", "phase": "regular",
                "prices_at": "2026-12-03T09:50:00-05:00", "spy_ret_1d": 0.001,
                "candidates": [
                    {"name": "AAA", "kind": "stock", "setup": "edgar_8k_catalyst", "direction": "long", "hedge": "XLK",
                     "why": "8-K 1.01 deal", "chart": "tight", "numbers": {"atr_pct": 0.03}},
                    {"name": "BBB", "kind": "stock", "setup": "breakdown", "direction": "short", "hedge": "SPY",
                     "why": "weak", "chart": "down", "numbers": {"atr_pct": 0.03}},
                ],
            }
            (jdir / "screens" / "live" / "2026-12-03-morning.json").write_text(json.dumps(sc))
            (jdir / "research" / "agents" / "2026-12-03-morning.json").write_text(json.dumps({
                "runs": [{"agents": [
                    {"names": [], "model": "sonnet", "report": "Market narrative: tech leading, rates steady."},
                    {"names": ["AAA"], "model": "sonnet", "report": "AAA signed a major 5-year supply agreement."},
                    {"names": ["BBB"], "model": "sonnet", "report": "BBB drifted lower with no catalyst."},
                ]}]
            }))

            def fake_runner(prompt, *, model, effort, timeout):
                if "Stage 1: Independent Batch" in prompt:
                    cand = "AAA" if "`AAA`" in prompt else "BBB"
                    return {
                        "text": json.dumps({
                            "evaluations": [{
                                "candidate": cand, "decision": "take" if cand == "AAA" else "pass",
                                "conviction": 4 if cand == "AAA" else 2, "p_win": 64 if cand == "AAA" else 43,
                                "reason": f"{cand} verdict reason.", "card": f"{cand} concise card.",
                                "reasoning": {"what_changed": "deal", "story": "5y contract", "chart": "coiled", "coming": "none", "case_against": "execution"},
                                "wrong_if": "contract cancelled", "hedge": None, "hedge_why": "Outright captures full idiosyncratic repricing.",
                                "plan": {"horizon_days": 5, "stop": {"spread_pct": -4.5}},
                            }]
                        }),
                        "cost_usd": 0.02,
                    }
                return {
                    "text": json.dumps({
                        "summary": "Constructive tape; AAA stands out.",
                        "proposals": [
                            {"candidate": "AAA", "rank": 1, "decision": "take", "conviction": 4, "p_win": 64, "reason": "Strong contract catalyst."},
                            {"candidate": "BBB", "rank": 2, "decision": "pass", "conviction": 2, "p_win": 43, "reason": "No catalyst."},
                        ],
                    }),
                    "cost_usd": 0.03,
                }

            with patch.object(replay, "_repo_journal", return_value=jdir):
                res = replay.judge_live_pass(
                    "morning", session=date(2026, 12, 3), out_path=out_draft, runner=fake_runner, engine="v7_chunk1",
                )

            self.assertTrue(res["ok"])
            self.assertTrue(out_draft.exists())
            draft = json.loads(out_draft.read_text())
            self.assertEqual(draft["session"], "2026-12-03")
            self.assertEqual(draft["pass"], "morning")
            self.assertEqual(len(draft["proposals"]), 2)
            # Validate every draft item directly against live proposals._proposal()!
            cands = {c["name"]: (i, c) for i, c in enumerate(sc["candidates"], 1)}
            for raw in draft["proposals"]:
                p = proposals._proposal(raw, date(2026, 12, 3), sc, cands, kind="morning")
                if raw["candidate"] == "AAA":
                    self.assertEqual(p["decision"], "take")
                    self.assertEqual(p["long"], ["AAA"])
                    self.assertEqual(p["short"], [])  # outright hedge=None preserved!
                else:
                    self.assertEqual(p["decision"], "pass")
                    self.assertTrue(p["pass_case"]["why_not"])

    def test_judge_live_pass_v8_jury_unanimous_consensus(self):
        """Default `replay.judge_live_pass` runs v8_jury (3 parallel ballots, 3/3 unanimous TAKE consensus)."""
        import threading
        from factor_rotation.paper import proposals

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "journal"
            (jdir / "screens" / "live").mkdir(parents=True)
            (jdir / "research" / "agents").mkdir(parents=True)
            out_draft = Path(tmp) / "night-judged.json"

            sc = {
                "as_of": "2026-12-07",
                "candidates": [
                    {"name": "AAA", "kind": "stock", "setup": "earnings", "direction": "long", "hedge": "XLK",
                     "hedge_fit": {"corr_60d": 0.32, "beta": 1.0, "weak": False}, "atr_pct": 0.032, "facts": {}},
                    {"name": "BBB", "kind": "stock", "setup": "tape_shock", "direction": "long", "hedge": "XLI",
                     "hedge_fit": {"corr_60d": 0.55, "beta": 1.1, "weak": False}, "atr_pct": 0.028, "facts": {}},
                    {"name": "CCC", "kind": "stock", "setup": "tape_shock", "direction": "short", "hedge": "XLF",
                     "hedge_fit": {"corr_60d": 0.61, "beta": 0.9, "weak": False}, "atr_pct": 0.025, "facts": {}},
                ],
            }
            (jdir / "screens" / "live" / "2026-12-07-night.json").write_text(json.dumps(sc))
            (jdir / "research" / "agents" / "2026-12-07-night.json").write_text(json.dumps({
                "session": "2026-12-07", "pass": "night",
                "candidates": {
                    "AAA": [{"agent_id": "a1", "text": "AAA beat and raised FY guidance by 12%."}],
                    "BBB": [{"agent_id": "a2", "text": "BBB jumped on analyst upgrade, mixed fundamentals."}],
                    "CCC": [{"agent_id": "a3", "text": "CCC drifted lower with sector on no news."}],
                },
            }))

            call_orders: list[list[str]] = []
            lock = threading.Lock()

            def fake_runner(prompt: str, *, model: str, effort: str, timeout: int):
                self.assertEqual(model, "claude-sonnet-5-5")
                self.assertEqual(effort, "medium")
                # Detect candidate presentation order in this ballot
                import re
                order = re.findall(r"### \d+\. `(AAA|BBB|CCC)`", prompt)
                with lock:
                    ballot_num = len(call_orders)
                    call_orders.append(order)
                # Ballot #2 dissents on AAA hedge and BBB take so AAA is 3/3 (2/3 outright None) & BBB is 2/3 split
                is_dissent = ballot_num == 2
                aaa_hedge = "XLK" if is_dissent else None
                bbb_dec = "pass" if is_dissent else "take"
                return {
                    "text": json.dumps({
                        "summary": "Calm tape; AAA has the only clean beat-and-raise.",
                        "proposals": [
                            {
                                "candidate": "AAA", "rank": 1, "decision": "take", "conviction": 4, "p_win": 66,
                                "reason": "Clean beat and FY guide raise.",
                                "reasoning": {"what_changed": "FY raise", "story": "Enterprise ramp",
                                              "chart": "Gap above base", "coming": "None", "case_against": "Valuation"},
                                "wrong_if": "Management walks back enterprise guide.",
                                "hedge": aaa_hedge,
                                "hedge_why": "Outright captures idiosyncratic guide raise without XLK drag.",
                                "plan": {"horizon_days": 5, "stop": {"spread_pct": -5.0}},
                            },
                            {
                                "candidate": "BBB", "rank": 2, "decision": bbb_dec,
                                "conviction": 3 if bbb_dec == "take" else 2,
                                "p_win": 56 if bbb_dec == "take" else 48,
                                "reason": "Upgrade pop already priced in." if bbb_dec == "pass" else "Upgrade momentum.",
                                "pass_case": {"case_for": "Upgrade", "case_against": "Priced in", "why_not": "Mixed tape"},
                            },
                            {
                                "candidate": "CCC", "rank": 3, "decision": "pass", "conviction": 1, "p_win": 41,
                                "reason": "Routine sector drift, no catalyst.",
                                "pass_case": {"case_for": "Weak tape", "case_against": "No news", "why_not": "No edge"},
                            },
                        ],
                    }),
                    "cost_usd": 0.22,
                }

            with patch.object(replay, "_repo_journal", return_value=jdir):
                res = replay.judge_live_pass("night", session=date(2026, 12, 7), out_path=out_draft, runner=fake_runner)

            self.assertTrue(res["ok"])
            self.assertEqual(len(call_orders), 3)
            self.assertIn(["AAA", "BBB", "CCC"], call_orders)
            self.assertIn(["CCC", "BBB", "AAA"], call_orders)
            self.assertAlmostEqual(res["cost_usd"], 0.66, places=2)
            self.assertEqual(len(res["takes"]), 1)
            self.assertEqual(res["takes"][0]["candidate"], "AAA")

            draft = json.loads(out_draft.read_text())
            by_name = {p["candidate"]: p for p in draft["proposals"]}
            self.assertEqual(by_name["AAA"]["decision"], "take")
            self.assertEqual(by_name["AAA"]["conviction"], 3)
            self.assertEqual(by_name["AAA"]["rank"], 1)
            self.assertIsNone(by_name["AAA"]["hedge"])  # 2/3 majority chose outright None
            self.assertIn("[3/3 jury]", by_name["AAA"]["reason"])

            self.assertEqual(by_name["BBB"]["decision"], "pass")
            self.assertEqual(by_name["BBB"]["conviction"], 2)  # split 2/3 -> c2 pass
            self.assertEqual(by_name["BBB"]["rank"], 2)
            self.assertIn("[2/3 jury]", by_name["BBB"]["reason"])

            self.assertEqual(by_name["CCC"]["decision"], "pass")
            self.assertEqual(by_name["CCC"]["conviction"], 1)  # 0/3 -> c1 pass
            self.assertEqual(by_name["CCC"]["rank"], 3)
            self.assertIn("[0/3 jury]", by_name["CCC"]["reason"])

            # Every draft item validates cleanly through live proposals._proposal()
            cands = {c["name"]: (i, c) for i, c in enumerate(sc["candidates"], 1)}
            for raw in draft["proposals"]:
                p = proposals._proposal(raw, date(2026, 12, 7), sc, cands, kind="night")
                if raw["candidate"] == "AAA":
                    self.assertEqual(p["decision"], "take")
                    self.assertEqual(p["long"], ["AAA"])
                    self.assertEqual(p["short"], [])
                else:
                    self.assertEqual(p["decision"], "pass")
                    self.assertTrue(p["pass_case"]["why_not"])

    def test_options_rv20_triage_packet_and_v7_market_caps(self):
        import os
        from factor_rotation.paper import options, screen_v7, triage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "data" / "bars_daily"
            bdir.mkdir(parents=True)
            dates = pd.bdate_range("2026-10-01", periods=30)
            closes = [30.0 + (i % 4) * 0.5 for i in range(len(dates))]
            pd.DataFrame({"date": dates, "close": closes}).to_parquet(bdir / "symbol=BF_B.parquet")
            pdir = root / "data" / "pass-packets" / "2026-12-04-night"
            pdir.mkdir(parents=True)
            (pdir / "BF_B.md").write_text("Brown-Forman 8-K summary")

            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                px, rv = options._rv20("BF B", date(2026, 12, 4))
                self.assertAlmostEqual(px, closes[-1])
                self.assertIsNotNone(rv)
                self.assertGreater(rv, 0.0)
                self.assertIn("Brown-Forman", triage._packet_snippet("2026-12-04", "night", "BF B"))
            finally:
                os.chdir(old_cwd)

        fake_caps = {"caps": {"AAA": {"cap": 2_500_000_000, "as_of": "2026-12-04"}, "BBB": 8_000_000_000}}
        with patch.object(screen_v7.caps_mod, "load", return_value=fake_caps):
            loaded = screen_v7._load_market_caps()
        self.assertEqual(loaded, {"AAA": 2_500_000_000.0, "BBB": 8_000_000_000.0})


if __name__ == "__main__":
    unittest.main()
