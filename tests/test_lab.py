import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factor_rotation.paper import lab, replay


class TestReplayLab(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_config_defaults_and_enqueue(self):
        cfg = lab.load_config(self.root)
        self.assertEqual(cfg["model"], "claude-sonnet-5-5")
        self.assertEqual(cfg["sandbox_until"], lab.DEFAULT_SANDBOX_UNTIL)

        item = lab.enqueue(
            "exp_a", variant="calibrated", micro=True, regime=True, chunk_size=5, hypothesis="test combo", root=self.root
        )
        self.assertEqual(item["status"], "pending")
        self.assertTrue(item["micro"])
        self.assertTrue(item["regime"])
        self.assertEqual(item["chunk_size"], 5)

        with self.assertRaises(ValueError):
            lab.enqueue("exp_a", root=self.root)

    def test_guardrail_rejects_non_sonnet_model(self):
        cfg = lab.load_config(self.root)
        cfg["model"] = "claude-fable-5-2"
        lab.config_path(self.root).write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):
            lab.run_cycle(root=self.root)

    def test_canary_kill_and_champion_auto_shuffle(self):
        lab.enqueue("loser_exp", variant="calibrated", hypothesis="should die at canary", root=self.root)
        lab.enqueue("winner_exp", variant="calibrated", micro=True, regime=True, chunk_size=5, hypothesis="should win + shuffle", root=self.root)

        calls = []
        score_compares = []

        def fake_run(name, **kwargs):
            calls.append((name, kwargs.get("passes_spec"), kwargs.get("until"), bool(kwargs.get("shuffle", False)), kwargs.get("chunk_size")))
            cost = 1.5 if kwargs.get("passes_spec") == "canary" else 4.0
            return {"name": name, "ok": 8 if kwargs.get("passes_spec") == "canary" else 19, "total": 19, "cost_usd": cost}

        def fake_score(name, **kwargs):
            score_compares.append(kwargs.get("compare"))
            if name == "loser_exp":
                return {"overall": {"variant": {"default_gap_bp": -20.0, "take_mean_r": -0.05, "takes": 20}}}
            if name == "winner_exp":
                return {"overall": {"variant": {"default_gap_bp": 240.0, "take_mean_r": 0.35, "takes": 60}}}
            if name == "winner_exp_shuf":
                return {"overall": {"variant": {"default_gap_bp": 195.0, "take_mean_r": 0.28, "takes": 58}}}
            return {"overall": {"variant": {"default_gap_bp": 80.0, "take_mean_r": 0.15, "takes": 40}}}

        with mock.patch.object(replay, "run_experiment", side_effect=fake_run), \
             mock.patch.object(replay, "score_experiment", side_effect=fake_score), \
             mock.patch.object(replay, "build_registry", return_value={}), \
             mock.patch.object(replay, "list_passes", return_value=[]):
            res = lab.run_cycle(budget_usd=20.0, root=self.root)

        # loser_exp ran ONLY canary (strictly <= sandbox_until); winner_exp ran canary -> settled -> shuffle with chunk_size=5
        self.assertEqual(
            calls,
            [
                ("loser_exp", "canary", lab.DEFAULT_SANDBOX_UNTIL, False, None),
                ("winner_exp", "canary", lab.DEFAULT_SANDBOX_UNTIL, False, 5),
                ("winner_exp", "settled", lab.DEFAULT_SANDBOX_UNTIL, False, 5),
                ("winner_exp_shuf", "settled", lab.DEFAULT_SANDBOX_UNTIL, True, 5),
            ],
        )
        self.assertTrue(all(c is None for c in score_compares))
        q = {it["name"]: it for it in lab.load_queue(self.root)}
        self.assertEqual(q["loser_exp"]["status"], "canary_failed")
        self.assertEqual(q["winner_exp"]["status"], "champion_verified")
        self.assertTrue(lab.digest_path(self.root).exists())
        self.assertTrue(lab.log_path(self.root).exists())
        self.assertEqual(len(res["events"]), 2)

    def test_error_postmortem_reads_real_proposal_schema(self):
        pdir = self.root / "demo_exp" / "passes"
        pdir.mkdir(parents=True)
        (self.root / "demo_exp" / "meta.json").write_text(json.dumps({"name": "demo_exp"}))
        props = [
            {"id": "1", "session": "2026-11-18", "pass": "night", "name": "AAA", "setup": "edgar_8k", "direction": "long",
             "decision": "take", "conviction": 4, "p_win": 65, "rank": 1, "reason": "bad take"},
            {"id": "2", "session": "2026-11-18", "pass": "night", "name": "BBB", "setup": "earnings", "direction": "long",
             "decision": "pass", "conviction": 2, "p_win": 45, "rank": 2, "reason": "missed winner"},
        ]
        (pdir / "2026-11-18-night.json").write_text(json.dumps({"ok": True, "session": "2026-11-18", "pass": "night", "proposals": props}))

        fake_scored = [
            {"id": "1", "session": "2026-11-18", "pass": "night", "pass_key": "2026-11-18-night", "name": "AAA",
             "setup": "edgar_8k", "direction": "long", "decision": "take", "conviction": 4, "p_win": 65, "rank": 1,
             "plan_bps": -450.0, "plan_mature": True, "plan_r": -0.9, "default_plan_bps": -450.0, "eff_bps": -450.0, "eff_r": -0.9},
            {"id": "2", "session": "2026-11-18", "pass": "night", "pass_key": "2026-11-18-night", "name": "BBB",
             "setup": "earnings", "direction": "long", "decision": "pass", "conviction": 2, "p_win": 45, "rank": 2,
             "plan_bps": 620.0, "plan_mature": True, "plan_r": 1.24, "default_plan_bps": 620.0, "eff_bps": 620.0, "eff_r": 1.24},
        ]
        with mock.patch.object(replay, "score_proposals", return_value=fake_scored):
            pm = lab.error_postmortem("demo_exp", top_k=5, root=self.root)

        self.assertEqual(len(pm["worst_takes"]), 1)
        self.assertEqual(pm["worst_takes"][0]["candidate"], "AAA")
        self.assertEqual(pm["worst_takes"][0]["ret_bp"], -450.0)
        self.assertEqual(pm["worst_takes"][0]["r_mult"], -0.9)
        self.assertEqual(len(pm["biggest_missed_winners"]), 1)
        self.assertEqual(pm["biggest_missed_winners"][0]["candidate"], "BBB")
        self.assertEqual(pm["biggest_missed_winners"][0]["ret_bp"], 620.0)

    def test_error_postmortem_excludes_vault_passes_by_default(self):
        pdir = self.root / "mixed_exp" / "passes"
        pdir.mkdir(parents=True)
        (self.root / "mixed_exp" / "meta.json").write_text(json.dumps({"name": "mixed_exp"}))
        sbx_props = [
            {"id": "1", "session": "2026-11-24", "pass": "night", "name": "SBX", "setup": "edgar_8k", "direction": "long",
             "decision": "take", "conviction": 4, "p_win": 65, "rank": 1, "reason": "sandbox take"},
        ]
        vault_props = [
            {"id": "2", "session": "2026-11-25", "pass": "night", "name": "VLT_BAD", "setup": "earnings", "direction": "long",
             "decision": "take", "conviction": 4, "p_win": 70, "rank": 1, "reason": "vault take must not leak"},
            {"id": "3", "session": "2026-11-25", "pass": "night", "name": "VLT_MISS", "setup": "earnings", "direction": "long",
             "decision": "pass", "conviction": 2, "p_win": 45, "rank": 2, "reason": "vault miss must not leak"},
        ]
        (pdir / "2026-11-24-night.json").write_text(json.dumps({"ok": True, "session": "2026-11-24", "pass": "night", "proposals": sbx_props}))
        (pdir / "2026-11-25-night.json").write_text(json.dumps({"ok": True, "session": "2026-11-25", "pass": "night", "proposals": vault_props}))

        def fake_score(props, **kwargs):
            return [
                {"id": p["id"], "session": p["session"], "pass": p["pass"], "pass_key": f"{p['session']}-{p['pass']}",
                 "name": p["name"], "setup": p["setup"], "direction": p["direction"], "decision": p["decision"],
                 "conviction": p["conviction"], "p_win": p["p_win"], "rank": p["rank"],
                 "plan_bps": -900.0 if p["name"] == "VLT_BAD" else (800.0 if p["name"] == "VLT_MISS" else -150.0),
                 "plan_mature": True, "plan_r": -0.3, "default_plan_bps": -150.0, "eff_bps": -150.0, "eff_r": -0.3}
                for p in props
            ]

        with mock.patch.object(replay, "score_proposals", side_effect=fake_score):
            pm = lab.error_postmortem("mixed_exp", top_k=5, root=self.root)
            pm_all = lab.error_postmortem("mixed_exp", top_k=5, root=self.root, include_vault=True)

        self.assertEqual(pm["sandbox_until"], lab.DEFAULT_SANDBOX_UNTIL)
        self.assertEqual(pm["excluded_vault"], 2)
        self.assertEqual([r["candidate"] for r in pm["worst_takes"]], ["SBX"])
        self.assertEqual(pm["biggest_missed_winners"], [])
        self.assertEqual(pm_all["excluded_vault"], 0)
        self.assertEqual([r["candidate"] for r in pm_all["worst_takes"]], ["VLT_BAD", "SBX"])
        self.assertEqual([r["candidate"] for r in pm_all["biggest_missed_winners"]], ["VLT_MISS"])

    def test_vault_exam_unwraps_variant_and_baseline_and_forwards_chunk_size(self):
        (self.root / "cand_exp").mkdir(parents=True)
        (self.root / "cand_exp" / "meta.json").write_text(json.dumps({
            "name": "cand_exp", "variant": "calibrated", "effort": "medium", "include_micro": True, "chunk_size": 5
        }))
        (self.root / "sonnet_v6").mkdir(parents=True)
        (self.root / "sonnet_v6" / "meta.json").write_text(json.dumps({
            "name": "sonnet_v6", "variant": "v6", "effort": "medium"
        }))
        vault_passes = [
            {"session": f"2026-11-{25 + i}", "pass": "night", "key": f"2026-11-{25 + i}-night", "settled_frac": 1.0, "has_marks": True}
            for i in range(6)
        ]
        run_calls = []

        def fake_run(name, **kwargs):
            run_calls.append((name, kwargs.get("chunk_size"), kwargs.get("include_micro")))
            return {"name": name, "ok": 6, "total": 6, "cost_usd": 1.2}

        fake_sc = {
            "overall": {
                "variant": {"takes": 18, "take_mean_bp": 210.0, "default_gap_bp": 180.0, "take_mean_r": 0.25, "rank_ic": 0.21},
                "baseline": {"takes": 14, "take_mean_bp": 90.0, "default_gap_bp": 65.0, "take_mean_r": 0.11, "rank_ic": 0.12},
            }
        }
        with mock.patch.object(replay, "list_passes", return_value=vault_passes), \
             mock.patch.object(replay, "run_experiment", side_effect=fake_run), \
             mock.patch.object(replay, "score_experiment", return_value=fake_sc):
            res = lab.run_vault_exam("cand_exp", root=self.root)

        self.assertTrue(res["promoted"])
        self.assertEqual(res["challenger_overall"]["default_gap_bp"], 180.0)
        self.assertEqual(res["baseline_overall"]["default_gap_bp"], 65.0)
        self.assertEqual(run_calls, [("vault_cand_exp", 5, True), ("vault_sonnet_v6", None, False)])
        self.assertTrue(lab.vault_log_path(self.root).exists())

    def test_vault_refuses_when_too_few_settled_passes(self):
        with mock.patch.object(replay, "list_passes", return_value=[
            {"session": "2026-11-26", "pass": "night", "key": "2026-11-26-night", "settled_frac": 0.0, "has_marks": True},
        ]):
            vs = lab.vault_status(self.root)
            self.assertFalse(vs["ready"])
            self.assertEqual(vs["vault_settled"], 0)
            self.assertEqual(vs["vault_pending"], 1)
            with self.assertRaises(ValueError):
                lab.run_vault_exam("sonnet_cal_both", root=self.root)


if __name__ == "__main__":
    unittest.main()
