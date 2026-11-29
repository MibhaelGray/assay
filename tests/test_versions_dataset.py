"""System versions (paper/versions.py) and the verdict table (paper/dataset.py).

    uv run python -m unittest tests.test_versions_dataset
"""

import csv
import os
import unittest
from unittest import mock

from factor_rotation import passes
from factor_rotation.paper import dataset, versions
from test_three_pass import SUNDAY_NIGHT, Pass, verdict


class Labels(unittest.TestCase):
    def test_everything_before_conviction_v2_is_one_bucket_and_v5_starts_on_11_30(self):
        self.assertEqual([versions.label(s) for s in ("2026-11-09", "2026-11-27", "2026-11-29", "2026-11-30", "2027-01-04")],
                         ["pre-v5", "pre-v5", "pre-v5", "v5", "v5"])

    def test_the_ledger_runs_forward(self):
        froms = [v["from"] for v in versions.VERSIONS[1:]]
        self.assertEqual(froms, sorted(froms))
        self.assertIsNone(versions.VERSIONS[0]["from"])


class Fingerprint(unittest.TestCase):
    def test_same_setup_same_id(self):
        with mock.patch.dict(os.environ, {"FR_JUDGE_MODEL": "claude-fable-5-2", "FR_JUDGE_EFFORT": "high"}):
            a, b = versions.fingerprint(), versions.fingerprint()
        self.assertEqual(a["id"], b["id"])
        self.assertTrue(all(a[k] for k in ("skill", "prompts", "screen", "sizing")))

    def test_a_judge_change_moves_the_id_and_a_screen_change_does_not(self):
        with mock.patch.dict(os.environ, {"FR_JUDGE_MODEL": "claude-fable-5-2"}):
            base = versions.fingerprint()
        with mock.patch.dict(os.environ, {"FR_JUDGE_MODEL": "claude-opus-5-5"}):
            other = versions.fingerprint()
        self.assertNotEqual(base["id"], other["id"])
        real = versions._hash
        with mock.patch.dict(os.environ, {"FR_JUDGE_MODEL": "claude-fable-5-2"}), \
                mock.patch.object(versions, "_hash", lambda rels: "changed" if rels == versions.PARTS["screen"] else real(rels)):
            screen_moved = versions.fingerprint()
        self.assertEqual(screen_moved["id"], base["id"])
        self.assertNotEqual(screen_moved["screen"], base["screen"])

    def test_the_pass_tells_the_stamp_what_it_runs_on_and_cannot_read_the_table(self):
        self.assertEqual(passes.EFFORT, "high")
        self.assertIn("Read(**/journal/dataset/**)", passes.DISALLOWED)
        self.assertIn("Bash(*fr paper dataset*)", passes.DISALLOWED)


class Roles(unittest.TestCase):
    def test_every_column_has_a_role_and_nothing_learned_later_is_an_input(self):
        self.assertEqual(len(dataset.NAMES), len(set(dataset.NAMES)))
        self.assertTrue(all(r in dataset.ROLES for r in dataset.ROLE.values()))
        later = ("plan_bps", "default_plan_bps", "plan_best_bps", "plan_worst_bps", "spy_bps", "fill_status", "unfilled_reason",
                 "trade_id", "paper_bps", "exit_reason", "managed", "tag", "lesson", "settled")
        self.assertEqual({c: dataset.ROLE[c] for c in later}, {c: "outcome" for c in later})
        for c in ("setup", "door", "route", "conviction", "p_win", "rank", "stop_pct", "research_searches", "reason"):
            self.assertEqual(dataset.ROLE[c], "decision", c)
        for c in ("id", "session", "version", "fingerprint"):
            self.assertEqual(dataset.ROLE[c], "key", c)


class Structure(unittest.TestCase):
    def test_a_pair_names_its_hedge_and_an_outright_trade_has_none(self):
        self.assertEqual(dataset._legs({"direction": "long", "long": ["CRWD"], "short": ["IGV"]}),
                         {"structure": "pair", "long_legs": "CRWD", "short_legs": "IGV", "n_long": 1, "n_short": 1, "hedge_legs": "IGV"})
        basket = dataset._legs({"direction": "short", "long": ["XLB"], "short": ["SHW", "ECL"]})
        self.assertEqual((basket["structure"], basket["hedge_legs"], basket["short_legs"]), ("pair", "XLB", "SHW ECL"))
        self.assertEqual(dataset._legs({"direction": "short", "long": [], "short": ["TGT"]})["structure"], "outright_short")
        self.assertEqual(dataset._legs({"direction": "long", "long": ["LI"], "short": []})["hedge_legs"], None)
        self.assertEqual(dataset._legs({"direction": "long", "long": [], "short": []})["structure"], "none")


class StampAndTable(Pass):
    def test_every_verdict_and_the_pass_carry_the_version_and_fingerprint(self):
        self.screen("night", "AAA", "BBB")
        with mock.patch.dict(os.environ, {"FR_JUDGE_MODEL": "claude-fable-5-2", "FR_JUDGE_EFFORT": "high"}):
            _, doc, _ = self.record("night", SUNDAY_NIGHT, verdict("AAA", 1), verdict("BBB", 2, "pass", 2))
        for p in [*doc["proposals"], doc["passes"][0]]:
            self.assertEqual(p["version"], "pre-v5")          # DAY is 2026-11-09
            self.assertEqual(p["fingerprint"]["judge_model"], "claude-fable-5-2")
            self.assertEqual(p["fingerprint"]["judge_effort"], "high")
        self.assertEqual(len({p["fingerprint"]["id"] for p in doc["proposals"]}), 1)

    def test_the_table_has_one_row_a_verdict_with_its_labels(self):
        self.screen("night", "AAA", "BBB")
        self.record("night", SUNDAY_NIGHT, verdict("AAA", 1), verdict("BBB", 2, "pass", 2))
        r = dataset.build()
        self.assertEqual((r["verdicts"], r["takes"]), (2, 1))
        with open(r["path"]) as f:
            table = list(csv.DictReader(f))
        self.assertEqual(list(table[0]), dataset.NAMES)
        self.assertEqual([(t["name"], t["decision"], t["version"], t["version_stamped"], t["screen_rank"]) for t in table],
                         [("AAA", "take", "pre-v5", "True", "1"), ("BBB", "pass", "pre-v5", "True", "2")])
        self.assertTrue(all(t["door"] and t["route"] and t["setup"] and t["p_win"] for t in table))
        self.assertTrue((dataset.folder() / "versions.csv").exists())
        readme = (dataset.folder() / "README.md").read_text()
        self.assertTrue(all(f"`{c}`" in readme for c in dataset.NAMES))

    def test_a_verdict_recorded_before_stamps_existed_reads_its_version_from_the_date(self):
        self.screen("night", "AAA")
        _, doc, _ = self.record("night", SUNDAY_NIGHT, verdict("AAA", 1))
        path = dataset.proposals.root() / "proposals" / f"{doc['session']}.json"
        import json
        old = json.loads(path.read_text())
        for p in old["proposals"]:
            p.pop("version"), p.pop("fingerprint")
        path.write_text(json.dumps(old))
        row = dataset.rows()[0]
        self.assertEqual((row["version"], row["version_stamped"], row["fingerprint"]), ("pre-v5", False, None))


if __name__ == "__main__":
    unittest.main()
