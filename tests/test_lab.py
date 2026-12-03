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

        item = lab.enqueue("exp_a", variant="calibrated", micro=True, regime=True, hypothesis="test combo", root=self.root)
        self.assertEqual(item["status"], "pending")
        self.assertTrue(item["micro"])
        self.assertTrue(item["regime"])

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
        lab.enqueue("winner_exp", variant="calibrated", micro=True, regime=True, hypothesis="should win + shuffle", root=self.root)

        calls = []

        def fake_run(name, **kwargs):
            calls.append((name, kwargs.get("passes_spec"), kwargs.get("until"), bool(kwargs.get("shuffle", False))))
            cost = 1.5 if kwargs.get("passes_spec") == "canary" else 4.0
            return {"name": name, "ok": 8 if kwargs.get("passes_spec") == "canary" else 19, "total": 19, "cost_usd": cost}

        def fake_score(name, **kwargs):
            if name == "loser_exp":
                return {"overall": {"def_gap_bp": -20.0, "mean_r": -0.05, "takes": 20}}
            if name == "winner_exp":
                return {"overall": {"def_gap_bp": 240.0, "mean_r": 0.35, "takes": 60}}
            if name == "winner_exp_shuf":
                return {"overall": {"def_gap_bp": 195.0, "mean_r": 0.28, "takes": 58}}
            return {"overall": {"def_gap_bp": 80.0, "mean_r": 0.15, "takes": 40}}

        with mock.patch.object(replay, "run_experiment", side_effect=fake_run), \
             mock.patch.object(replay, "score_experiment", side_effect=fake_score), \
             mock.patch.object(replay, "build_registry", return_value={}), \
             mock.patch.object(replay, "list_passes", return_value=[]):
            res = lab.run_cycle(budget_usd=20.0, root=self.root)

        # loser_exp ran ONLY canary (strictly <= sandbox_until); winner_exp ran canary -> settled -> shuffle
        self.assertEqual(
            calls,
            [
                ("loser_exp", "canary", lab.DEFAULT_SANDBOX_UNTIL, False),
                ("winner_exp", "canary", lab.DEFAULT_SANDBOX_UNTIL, False),
                ("winner_exp", "settled", lab.DEFAULT_SANDBOX_UNTIL, False),
                ("winner_exp_shuf", "settled", lab.DEFAULT_SANDBOX_UNTIL, True),
            ],
        )
        q = {it["name"]: it for it in lab.load_queue(self.root)}
        self.assertEqual(q["loser_exp"]["status"], "canary_failed")
        self.assertEqual(q["winner_exp"]["status"], "champion_verified")
        self.assertTrue(lab.digest_path(self.root).exists())
        self.assertTrue(lab.log_path(self.root).exists())
        self.assertEqual(len(res["events"]), 2)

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
