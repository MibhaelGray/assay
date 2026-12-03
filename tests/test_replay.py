"""Tests for offline judge replay & paired A/B harness (paper/replay.py)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from factor_rotation import bars, journal
from factor_rotation.paper import entries, learn, proposals, replay


def _make_bars(root: Path, symbols: list[str], dates: list[str], prices: dict[str, list[float]]) -> None:
    bdir = root / "bars_daily"
    bdir.mkdir(parents=True, exist_ok=True)
    for sym in symbols:
        cs = prices[sym]
        df = pd.DataFrame({
            "symbol": [sym] * len(cs),
            "date": pd.to_datetime(dates),
            "open": cs,
            "high": [c * 1.01 for c in cs],
            "low": [c * 0.99 for c in cs],
            "close": cs,
            "raw_close": cs,
            "volume": [5_000_000.0] * len(cs),
        })
        df.to_parquet(bdir / f"symbol={sym}.parquet", index=False)


def _seed_frozen_pass(jdir: Path, session: str, slot: str) -> dict:
    screen = {
        "session": session,
        "slot": slot,
        "as_of": "2026-11-17",
        "built_at": f"{session}T09:50:00-05:00",
        "prices_at": f"{session}T09:50:00-05:00",
        "phase": "regular",
        "live": True,
        "spy_ret_1d": -0.01,
        "regime": ["risk-off"],
        "overnight_sweep": {
            "swept": True,
            "hedges": [
                {"symbol": "QQQ", "spread": 0.00014, "dollars": 64_000_000},
                {"symbol": "SPY", "spread": 0.00015, "dollars": 9_600_000},
            ],
        },
        "candidates": [
            {
                "name": "AAA", "kind": "stock", "setup": "earnings_gap_held", "direction": "long",
                "door": "disclosure", "route": "earnings", "why": "gapped +6% on beat",
                "chart": "above 50d and 200d", "hedge": "SPY",
                "hedge_fit": {"corr_60d": 0.72, "beta_60d": 1.1, "weak": False},
                "numbers": {"close": 100.0, "atr_pct": 0.03}, "screen_rank": 1, "screen_tier": 2,
            },
            {
                "name": "BBB", "kind": "stock", "setup": "breakdown", "direction": "short",
                "door": "market_move", "route": "volume_shock", "why": "broke 20d low on 3x vol",
                "chart": "below 50d", "hedge": "SPY",
                "hedge_fit": {"corr_60d": 0.65, "beta_60d": 1.0, "weak": False},
                "numbers": {"close": 50.0, "atr_pct": 0.03}, "screen_rank": 2, "screen_tier": 4,
            },
            {
                "name": "CCC", "kind": "stock", "setup": "turn", "direction": "long",
                "door": "market_move", "route": "volume_shock", "why": "turned off 20d stretch",
                "chart": "mixed", "hedge": "SPY",
                "hedge_fit": {"corr_60d": 0.55, "beta_60d": 0.9, "weak": False},
                "numbers": {"close": 80.0, "atr_pct": 0.03}, "screen_rank": 3, "screen_tier": 4,
            },
            {
                "name": "DDD", "kind": "stock", "setup": "stretched", "direction": "short",
                "door": "market_move", "route": "chart_control", "why": "RSI 82 no turn",
                "chart": "extended", "hedge": "SPY",
                "hedge_fit": {"corr_60d": 0.50, "beta_60d": 1.0, "weak": False},
                "numbers": {"close": 40.0, "atr_pct": 0.03}, "screen_rank": 4, "screen_tier": 5,
            },
        ],
    }
    sc_path = jdir / "screens" / "live" / f"{session}-{slot}.json"
    sc_path.parent.mkdir(parents=True, exist_ok=True)
    sc_path.write_text(json.dumps(screen))

    agents = {
        "session": session,
        "pass": slot,
        "runs": [{
            "session_id": "test-sess",
            "agents": [
                {"names": [], "model": "claude-sonnet-5-5", "report": "Market is debating Fed policy and AI capex."},
                {"names": ["AAA"], "model": "claude-sonnet-5-5", "report": "AAA beat revenue by 8% and raised FY guide."},
                {"names": ["BBB"], "model": "claude-sonnet-5-5", "report": "BBB lost a major enterprise contract."},
                {"names": ["CCC"], "model": "claude-sonnet-5-5", "report": "CCC bounced with no company news."},
                {"names": ["DDD"], "model": "claude-sonnet-5-5", "report": "DDD has no catalyst; just extended."},
            ],
        }],
    }
    ag_path = jdir / "research" / "agents" / f"{session}-{slot}.json"
    ag_path.parent.mkdir(parents=True, exist_ok=True)
    ag_path.write_text(json.dumps(agents))

    side_doc = {
        "session": session,
        "symbols": {
            "AAA": {"facts": {"short_pct_float": 0.04, "est_change_30d": 0.05, "borrow_fee": 0.35}},
            "BBB": {"facts": {"short_pct_float": 0.14, "est_change_30d": -0.06, "borrow_fee": 2.10}},
        },
    }
    sd_path = jdir / "paper" / "side" / f"{session}.json"
    sd_path.parent.mkdir(parents=True, exist_ok=True)
    sd_path.write_text(json.dumps(side_doc))

    entry_doc = {
        "session": session,
        "handled": [slot],
        "trades": [],
        "marks": {slot: {"at": f"{session}T10:00:00-05:00", "prices": {"AAA": 100.0, "BBB": 50.0, "CCC": 80.0, "DDD": 40.0, "SPY": 500.0}}},
        "exits": [],
        "runs": [],
    }
    en_path = jdir / "paper" / "entries" / f"{session}.json"
    en_path.parent.mkdir(parents=True, exist_ok=True)
    en_path.write_text(json.dumps(entry_doc))
    return screen


def _good_draft(take_names: set[str], conv_map: dict[str, int] | None = None) -> dict:
    conv_map = conv_map or {}
    order = sorted(["AAA", "BBB", "CCC", "DDD"], key=lambda n: (0 if n in take_names else 1, -conv_map.get(n, 3 if n in take_names else 2), n))
    props = []
    for rk, nm in enumerate(order, 1):
        if nm in take_names:
            c = conv_map.get(nm, 3)
            props.append({
                "candidate": nm, "rank": rk, "decision": "take", "conviction": c, "p_win": 58 if c == 3 else 68,
                "reason": f"{nm} has a clean catalyst.",
                "reasoning": {"what_changed": "moved", "story": "catalyst", "chart": "clean", "coming": "none", "case_against": "macro"},
                "wrong_if": "guidance cut", "hedge_why": "Hedged against SPY to isolate stock alpha.",
                "plan": {"horizon_days": 3, "stop": {"spread_pct": -5.0}},
            })
        else:
            c = conv_map.get(nm, 2)
            props.append({
                "candidate": nm, "rank": rk, "decision": "pass", "conviction": c, "p_win": 44,
                "reason": f"{nm} lacks catalyst.",
                "pass_case": {"case_for": "moved", "case_against": "no edge", "why_not": "below bar"},
            })
    return {"summary": "test summary", "proposals": props}


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.jdir = self.root / "journal"
        self.ddir = self.root / "data"
        self.rdir = self.ddir / "replays"
        self.jdir.mkdir()
        self.ddir.mkdir()
        self.session = "2026-11-18"
        self.slot = "morning"
        self.screen = _seed_frozen_pass(self.jdir, self.session, self.slot)
        # Trading days after 2026-11-18: 11-18, 11-19, 11-20, 11-23, 11-24, 11-25 (covers 5-session default plans)
        dates = ["2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25"]
        # AAA (long) rallies +10%, BBB (short) falls -8%, CCC (long) flat, DDD (short) rises +4% (loser)
        _make_bars(self.ddir, ["AAA", "BBB", "CCC", "DDD", "SPY"], dates, {
            "AAA": [95.0, 100.0, 103.0, 106.0, 110.0, 110.0, 110.0],
            "BBB": [52.0, 50.0, 48.0, 47.0, 46.0, 46.0, 46.0],
            "CCC": [79.0, 80.0, 80.5, 80.0, 80.0, 80.0, 80.0],
            "DDD": [39.0, 40.0, 40.5, 41.0, 41.6, 41.6, 41.6],
            "SPY": [500.0, 500.0, 500.0, 500.0, 500.0, 500.0, 500.0],
        })
        # Also write a live proposal file where live took only CCC (flat) and passed AAA & BBB
        live_raw = _good_draft({"CCC"})
        live_props = replay._validate_draft(live_raw, self.session, self.slot, self.screen)
        for p in live_props:
            p["recorded_at"] = f"{self.session}T09:55:00-05:00"
        pp = self.jdir / "paper" / "proposals" / f"{self.session}.json"
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text(json.dumps({"session": self.session, "passes": [{"pass": self.slot}], "proposals": live_props}))

        self.patches = [
            patch.object(journal, "JOURNAL", self.jdir),
            patch.object(entries.book, "ROOT", self.jdir / "paper"),
            patch.object(bars, "bars_path", side_effect=lambda s: self.ddir / "bars_daily" / f"symbol={s}.parquet"),
            patch.object(bars, "load_intraday", return_value={}),
            patch.object(journal, "_bars_settled", return_value=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_dossier_leakage_hygiene_and_side_flag(self):
        d_no_side, m1 = replay.build_dossier(self.session, self.slot, include_side=False)
        self.assertEqual(m1["count"], 4)
        self.assertEqual(m1["covered"], 4)
        self.assertIn("AAA beat revenue by 8%", d_no_side)
        self.assertIn("Market is debating Fed policy", d_no_side)
        self.assertNotIn("Pre-open side facts", d_no_side)
        self.assertNotIn("borrow fee", d_no_side)
        # Never leaks live proposals
        self.assertNotIn("test summary", d_no_side)

        d_side, m2 = replay.build_dossier(self.session, self.slot, include_side=True)
        self.assertTrue(m2["include_side"])
        self.assertIn("Pre-open side facts", d_side)
        self.assertIn("IBKR borrow fee: 0.35%", d_side)

        # Deterministic shuffle preserves exact candidate set
        _, m_shuf = replay.build_dossier(self.session, self.slot, shuffle=True)
        self.assertEqual(set(m_shuf["candidates"]), set(m1["candidates"]))

    def test_extract_json_handles_fences(self):
        obj = replay._extract_json('```json\n{"summary": "hi", "proposals": []}\n```')
        self.assertEqual(obj["summary"], "hi")
        with self.assertRaises(ValueError):
            replay._extract_json("not json at all")

    def test_judge_pass_retries_on_validation_error(self):
        calls = []

        def fake_runner(prompt, *, model, effort, timeout):
            calls.append(prompt)
            if len(calls) == 1:
                # Missing DDD -> validation failure
                bad = _good_draft({"AAA"})
                bad["proposals"] = bad["proposals"][:-1]
                return {"text": json.dumps(bad), "cost_usd": 0.05}
            return {"text": json.dumps(_good_draft({"AAA", "BBB"}, {"AAA": 4, "BBB": 3})), "cost_usd": 0.06}

        res = replay.judge_pass(self.session, self.slot, rubric="test rubric", runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 2)
        self.assertAlmostEqual(res["cost_usd"], 0.11, places=4)
        self.assertIn("missing 1 candidate", calls[1].lower())
        takes = [p for p in res["proposals"] if p["decision"] == "take"]
        self.assertEqual({p["name"] for p in takes}, {"AAA", "BBB"})

    def test_run_resumable_and_paired_score_vs_live(self):
        run_calls = 0

        def fake_runner(prompt, *, model, effort, timeout):
            nonlocal run_calls
            run_calls += 1
            return {"text": json.dumps(_good_draft({"AAA", "BBB"}, {"AAA": 4, "BBB": 3})), "cost_usd": 0.10}

        out1 = replay.run_experiment(
            "exp_cal", variant="calibrated", passes_spec="all",
            workers=1, root=self.rdir, runner=fake_runner,
        )
        self.assertEqual(out1["ok"], 1)
        self.assertEqual(run_calls, 1)

        # Second run without --force uses cache (0 new calls)
        out2 = replay.run_experiment(
            "exp_cal", variant="calibrated", passes_spec="all",
            workers=1, root=self.rdir, runner=fake_runner,
        )
        self.assertEqual(out2["cached"], 1)
        self.assertEqual(run_calls, 1)

        # Score paired against live (live took CCC=0bp, variant took AAA=+1000bp & BBB=+800bp!)
        sc = replay.score_experiment("exp_cal", compare="live", split="2026-11-17",
                                     root=self.rdir, today=date(2026, 12, 2))
        ov = sc["overall"]
        self.assertEqual(ov["variant"]["takes"], 2)
        self.assertAlmostEqual(ov["variant"]["take_mean_bp"], 900.0, places=0)
        self.assertEqual(ov["variant"]["conviction_counts"]["4"], 1)
        self.assertEqual(ov["baseline"]["takes"], 1)
        self.assertAlmostEqual(ov["baseline"]["take_mean_bp"], 0.0, places=0)
        self.assertEqual(ov["paired"]["added_takes"]["n"], 2)
        self.assertEqual(ov["paired"]["dropped_takes"]["n"], 1)
        self.assertAlmostEqual(ov["paired"]["added_takes"]["mean_bp"], 900.0, places=0)
        self.assertAlmostEqual(ov["paired"]["dropped_takes"]["mean_bp"], 0.0, places=0)

        txt = replay.format_report(sc)
        self.assertIn("Replay scorecard: exp_cal", txt)
        self.assertIn("Added takes (var only)", txt)
        self.assertIn("Holdout (session > 2026-11-17)", txt)

    def test_model_cutoff_blocks_pre_cutoff_passes(self):
        # Explicit --since at or after session filters it out
        self.assertEqual(replay.select_passes("all", since="2026-11-18"), [])
        self.assertEqual(len(replay.select_passes("all", since="2026-11-17")), 1)
        # Registered model cutoff after session blocks replay automatically
        with patch.dict(replay.MODEL_CUTOFFS, {"future-model-2027": "2027-01-31"}):
            self.assertEqual(replay.select_passes("all", model="future-model-2027"), [])
            with self.assertRaises(ValueError):
                replay.run_experiment("exp_future", model="future-model-2027", passes_spec="all", root=self.rdir)

    def test_fast_compact_auto_repair_cache_prefix_and_sweep(self):
        seen_prompts: list[str] = []

        def fake_runner(prompt, *, model, effort, timeout):
            seen_prompts.append(prompt)
            # Emit compact pass items (NO pass_case) + slightly out-of-order ranks & out-of-bounds stop to test auto_repair.
            draft = {
                "summary": "compact test",
                "proposals": [
                    {
                        "candidate": "AAA", "rank": 2, "decision": "take", "conviction": 4, "p_win": 66.4,
                        "reason": "clean beat",
                        "reasoning": {"what_changed": "up", "story": "beat", "chart": "good", "coming": "none", "case_against": "macro"},
                        "wrong_if": "guide cut", "hedge_why": "SPY hedge fits.",
                        "plan": {"horizon_days": 4, "stop": {"spread_pct": 99.0}},  # positive & above cap -> auto-clamped
                    },
                    {"candidate": "BBB", "rank": 1, "decision": "pass", "conviction": 2, "p_win": 44, "reason": "no catalyst"},
                    {"candidate": "CCC", "rank": 4, "decision": "pass", "conviction": 2, "p_win": 41, "reason": "noise"},
                    {"candidate": "DDD", "rank": 3, "decision": "pass", "conviction": 1, "p_win": 32, "reason": "extended"},
                ],
            }
            return {"text": json.dumps(draft), "cost_usd": 0.04, "cache_read_tokens": 20000}

        outs = replay.run_sweep(
            [("sw_v6", "v6"), ("sw_cal", "calibrated")],
            passes_spec="all", workers=2, fast=True, root=self.rdir, runner=fake_runner,
        )
        self.assertEqual(len(outs), 2)
        self.assertEqual(outs[0]["ok"], 1)
        self.assertEqual(outs[1]["ok"], 1)
        # Verify cache-friendly prefix: both arms share the exact same dossier prefix before "---\n\n## Judging Instructions"
        self.assertEqual(len(seen_prompts), 2)
        pref0 = seen_prompts[0].split("\n\n---\n\n## Judging Instructions")[0]
        pref1 = seen_prompts[1].split("\n\n---\n\n## Judging Instructions")[0]
        self.assertEqual(pref0, pref1)
        self.assertTrue(pref0.startswith("# Frozen Pass Dossier"))
        # Verify auto-repair ranked AAA (#1 take c4) above passes and clamped stop
        aaa = next(p for p in outs[0]["results"][0]["proposals"] if p["name"] == "AAA")
        self.assertEqual(aaa["rank"], 1)
        self.assertLessEqual(aaa["plan"]["stop"]["spread_pct"], -1.0)
        # Verify disk outcome cache is written and reused on second score call
        sc1 = replay.score_experiment("sw_cal", compare="sw_v6", root=self.rdir, today=date(2026, 12, 2))
        self.assertTrue((self.rdir / replay.OUTCOME_CACHE_FILE).exists())
        with patch.object(bars, "load", side_effect=AssertionError("should not reload bars on warm cache")):
            sc2 = replay.score_experiment("sw_cal", compare="sw_v6", root=self.rdir, today=date(2026, 12, 2))
        self.assertEqual(sc1["overall"], sc2["overall"])

        # Verify default replay model is Sonnet 5.5 (never accidentally burns live Fable quota)
        self.assertEqual(replay.DEFAULT_MODEL, "claude-sonnet-5-5")

        # Verify structured registry & leaderboard artifacts
        reg = replay.build_registry(baseline="sw_v6", split="2026-11-17", min_passes=1, root=self.rdir, today=date(2026, 12, 2))
        self.assertEqual(len(reg["experiments"]), 2)
        self.assertTrue((self.rdir / "registry.json").exists())
        self.assertTrue((self.rdir / "registry.csv").exists())
        self.assertTrue((self.rdir / "LEADERBOARD.md").exists())
        self.assertTrue((self.rdir / "sw_cal" / "scorecard.json").exists())
        self.assertIn("# Assay Judge Replay Leaderboard", (self.rdir / "LEADERBOARD.md").read_text())

    def test_structural_dossier_feeds_no_market_tape_peer_edgar(self):
        # Mock daily bars & EDGAR backfill strictly point-in-time (< session)
        dates = pd.bdate_range("2026-09-01", "2026-11-25")
        df_sym = pd.DataFrame({
            "open": [100.0 + i * 0.5 for i in range(len(dates))],
            "high": [101.0 + i * 0.5 for i in range(len(dates))],
            "low": [99.0 + i * 0.5 for i in range(len(dates))],
            "close": [100.0 + i * 0.5 for i in range(len(dates))],
        }, index=dates)
        fake_edgar = {
            "AAA": [
                {"symbol": "AAA", "setup": "edgar_8k_catalyst", "filed": "2026-11-18", "items": ["1.01"]},  # future -> excluded!
                {"symbol": "AAA", "setup": "edgar_insider_buy", "filed": "2026-11-15", "value": 420000, "insiders": 2, "c_suite": True, "stake_increase_pct": 0.15},
            ],
        }
        with patch.object(replay, "_load_daily_cached", return_value=df_sym), \
             patch.object(replay, "_load_edgar_backfill", return_value=fake_edgar):
            txt, meta = replay.build_dossier(
                self.session, self.slot,
                include_market=False, include_market_tape=True, include_peer=True, include_edgar=True,
            )
        self.assertNotIn("## Market Context (Frozen Research Agent)", txt)
        self.assertIn("## Quantitative Market & Sector Tape", txt)
        self.assertIn("Peer/hedge relative run (point-in-time):", txt)
        self.assertIn("Form 4 disc BUY $420k (C-suite, 2-insider cluster, +15% stake) on 2026-11-15", txt)
        # Strictly point-in-time: filing on session date 2026-11-18 must NOT leak into 2026-11-18 dossier
        self.assertNotIn("8-K 1.01 on 2026-11-18", txt)
        self.assertFalse(meta["include_market"])
        self.assertTrue(meta["include_market_tape"])
        self.assertTrue(meta["include_peer"])
        self.assertTrue(meta["include_edgar"])


if __name__ == "__main__":
    unittest.main()
