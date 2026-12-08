"""The organisation (org.py): what starts an agent and what doesn't, the pass guard, the budget, the merge rule,
vault custody and the promotion gate. No test here starts Claude, touches git's remote or reads the real journal."""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from factor_rotation import org, passes
from factor_rotation.config import NY

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "launchd"))
import install  # noqa: E402


def at(hhmm: str, day: date = date(2026, 12, 8)) -> datetime:   # a Tuesday, a trading day
    h, m = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(h), int(m), tzinfo=NY)


def facts(needed=True, key="k1", status="amber"):
    return lambda now: {"needed": needed, "key": key, "status": status, "summary": "two findings", "text": "FACTS"}


class OrgCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name, value in (("STATE", root / "org"), ("COOLDOWN", root / "org" / "cooldown.json"), ("REPLAYS", root / "replays")):
            p = mock.patch.object(org, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.calls = []

    def claude(self, write=True, reply=None):
        def fake(prompt, *, model, effort, allow, minutes, key, max_turns=None):
            self.calls.append({"prompt": prompt, "model": model, "effort": effort, "allow": allow, "key": key})
            if write and key in org.RUNBOOKS:
                rb = org.RUNBOOKS[key]
                org._write(org.report_path(rb, datetime.now(NY)), "STATUS: green\n\nDone.\n")
            return reply or {"is_error": False, "result": "done", "total_cost_usd": 0.42, "num_turns": 5,
                             "usage": {"input_tokens": 1000, "output_tokens": 200}}
        return fake

    def run_at(self, key, when, **kw):
        with mock.patch.dict(org.FACTS, {key: kw.pop("facts", facts())}), mock.patch.object(org, "pass_busy", kw.pop("busy", lambda now: None)):
            return org.run(key, when, **kw)


class Definitions(unittest.TestCase):
    def test_the_installed_times_are_the_runbooks_times(self):
        self.assertEqual(tuple(install.ORG_SCHEDULE["org"]), org.TICK_TIMES)

    def test_every_agent_has_its_mandate_runbook_and_budget(self):
        self.assertTrue((org.DEFS / "charter.md").exists())
        weekly = org.budget()["weekly"]
        for rb in org.RUNBOOKS.values():
            self.assertTrue((org.DEFS / rb.dept / "mandate.md").exists(), rb.key)
            if rb.model:
                self.assertTrue((org.DEFS / rb.dept / f"{rb.name}.md").exists(), rb.key)
                self.assertGreater(weekly[rb.dept], 0, rb.key)
            self.assertIn(rb.key, org.FACTS)

    def test_fable_is_kept_for_the_few_runs_that_set_direction(self):
        daily_fable = [r.key for r in org.RUNBOOKS.values() if r.model == org.FABLE and r.days != "fri" and not r.repeat_days]
        self.assertEqual(daily_fable, [])

    def test_no_agent_can_push_merge_or_trade(self):
        for must in ("Bash(*git*push*)", "Bash(*gh pr merge*)", "Bash(*fr paper enter*)", "Read(.env)", "Agent"):
            self.assertIn(must, org.DENY)
        for rb in org.RUNBOOKS.values():
            self.assertFalse([t for t in rb.tools if t in ("Bash", "Write", "Edit") or t.startswith("Write(journal")], rb.key)

    def test_no_research_pass_can_read_the_organisations_files(self):
        for path in ("data/org", "data/replays"):
            for tool in ("Read", "Grep", "Glob"):
                self.assertIn(f"{tool}(**/{path}/**)", passes.DISALLOWED)

    def test_the_prompt_carries_charter_mandate_runbook_and_facts(self):
        rb = org.RUNBOOKS["engineering/triage"]
        text = org.prompt_for(rb, at("16:45"), {"text": "THE FACTS"})
        for part in ("Rules that do not bend", "Engineering and operations: mandate", "Daily triage", "THE FACTS", "STATUS: green"):
            self.assertIn(part, text)


class PassGuard(OrgCase):
    def test_no_agent_starts_close_before_a_pass(self):
        with mock.patch.object(Path, "exists", return_value=False):
            self.assertIsNone(org.pass_busy(at("08:45")))
            self.assertIn("09:45", org.pass_busy(at("09:10")))
            self.assertIsNone(org.pass_busy(at("16:45")))
            self.assertIn("20:30", org.pass_busy(at("20:00")))

    def test_a_running_pass_holds_every_agent(self):
        logs = Path(self.tmp.name) / "data" / "pass-logs"
        logs.mkdir(parents=True)
        (logs / "2026-12-08-morning.json").write_text(json.dumps({"pass": "morning", "status": "running", "started": at("09:45").isoformat()}))
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        self.assertIn("morning pass is running", org.pass_busy(at("10:30")))
        self.assertIsNone(org.pass_busy(at("16:45")))   # a sentinel left by a dead run stops holding things up

    def test_a_run_put_off_for_a_pass_is_not_recorded_and_is_tried_again(self):
        out = self.run_at("engineering/triage", at("16:45"), busy=lambda now: "the midday pass is running", claude=self.claude())
        self.assertEqual((out["mode"], self.calls, org._rows("runs")), ("defer", [], []))


class Running(OrgCase):
    def test_nothing_to_do_starts_no_agent(self):
        out = self.run_at("engineering/triage", at("16:45"), facts=facts(needed=False, status="green"), claude=self.claude())
        self.assertEqual((out["mode"], out["ok"], self.calls), ("code", True, []))
        self.assertEqual(org.report_status(org.report_path(org.RUNBOOKS["engineering/triage"], at("16:45"))), "green")

    def test_findings_start_the_runbooks_own_model(self):
        out = self.run_at("engineering/triage", datetime.now(NY), claude=self.claude())
        self.assertEqual((out["mode"], out["ok"], out["cost_usd"]), ("agent", True, 0.42))
        call = self.calls[0]
        self.assertEqual((call["model"], call["effort"]), (org.SONNET, "medium"))
        self.assertIn("Bash(uv run fr org merge:*)", call["allow"])
        self.assertNotIn("Bash(uv run fr org vault:*)", call["allow"])

    def test_every_path_a_runbook_may_write_is_granted_as_an_edit_too(self):
        for rb in org.RUNBOOKS.values():
            allow = org._allow(rb)
            for t in allow:
                if t.startswith("Write("):
                    self.assertIn("Edit(" + t[6:], allow, rb.key)

    def test_the_same_findings_are_not_sent_to_an_agent_twice(self):
        self.run_at("engineering/triage", datetime.now(NY), claude=self.claude())
        out = self.run_at("engineering/triage", datetime.now(NY), claude=self.claude())
        self.assertEqual((out["mode"], len(self.calls)), ("code", 1))
        out = self.run_at("engineering/triage", datetime.now(NY), facts=facts(key="k2"), claude=self.claude())
        self.assertEqual((out["mode"], len(self.calls)), ("agent", 2))

    def test_an_agent_that_leaves_no_report_is_a_failed_run(self):
        now = datetime.now(NY)
        out = self.run_at("engineering/triage", now, claude=self.claude(write=False))
        self.assertFalse(out["ok"])
        self.assertEqual(org.report_status(org.report_path(org.RUNBOOKS["engineering/triage"], now)), "red")

    def test_a_usage_limit_stops_every_department_until_tomorrow(self):
        now = datetime.now(NY)
        self.run_at("engineering/triage", now, claude=self.claude(write=False, reply={"is_error": True, "result": "Claude usage limit reached"}))
        self.assertIn("usage limit", org.cooling(now))
        out = self.run_at("chief/digest", now, claude=self.claude())
        self.assertEqual((out["mode"], len(self.calls)), ("defer", 1))

    def test_a_department_over_its_weekly_budget_does_not_start(self):
        now = datetime.now(NY)
        org._append("runs", {"at": now.isoformat(), "dept": "engineering", "cost_usd": 999})
        out = self.run_at("engineering/triage", now, claude=self.claude())
        self.assertEqual((out["mode"], self.calls), ("skip", []))
        self.assertIn("weekly budget", out["note"])


class Tick(OrgCase):
    def test_each_due_runbook_runs_once_and_a_deferred_one_is_tried_again(self):
        seen, defer = [], {"chief/digest"}

        def runner(key, now):
            seen.append(key)
            return {"key": key, "mode": "defer" if key in defer else "code", "ok": True}

        with mock.patch.object(org.journal, "is_trading_day", return_value=True):
            org.tick(at("17:30"), runner)
            self.assertEqual(seen, ["data/check", "engineering/merge", "engineering/triage", "evaluation/verdict", "desk/execution", "chief/digest"])
            defer.clear()
            seen.clear()
            org.tick(at("19:45"), runner)
            self.assertEqual(seen, ["chief/digest", "data/check"])   # the digest again, and the evening feed check
            seen.clear()
            org.tick(at("23:30"), runner)
            self.assertEqual(seen, ["lab/next", "lab/cycle"])       # the cycle once, not at both of its times

    def test_weekly_runbooks_wait_for_friday(self):
        seen = []
        with mock.patch.object(org.journal, "is_trading_day", return_value=True):
            org.tick(at("23:45", date(2026, 12, 11)), lambda key, now: seen.append(key) or {"key": key, "mode": "code", "ok": True})
        self.assertEqual(seen[-4:], ["evaluation/weekly", "chief/weekly", "lab/plan", "engineering/hygiene"])
        self.assertNotIn("lab/cycle", seen)   # no cycle on the night the lab plans


class MergeRule(OrgCase):
    def gh(self, files, branch="org/20261208-fix", state="OPEN"):
        def sh(cmd, cwd=None, timeout=120):
            out = ""
            if cmd[:3] == ["gh", "pr", "view"]:
                out = json.dumps({"state": state, "baseRefName": "main", "headRefName": branch, "title": "Fix"})
            elif cmd[:3] == ["git", "diff", "--numstat"]:
                out = "".join(f"5\t2\t{f}\n" for f in files)
            self.calls.append(cmd)
            return mock.Mock(returncode=0, stdout=out, stderr="")
        return sh

    def judge(self, files, review="clean", tests=True, when="17:00", **kw):
        with mock.patch.object(org, "_sh", self.gh(files, **kw)), mock.patch.object(org, "_tests", return_value=(tests, "tail")), \
             mock.patch.object(org, "review", return_value={"verdict": review, "notes": ["n"]}), \
             mock.patch.object(org.journal, "is_trading_day", return_value=True):
            return org.merge(7, at(when))

    def merged(self):
        return [c for c in self.calls if c[:3] == ["gh", "pr", "merge"]]

    def test_a_change_to_the_order_path_or_the_scoring_code_waits_for_the_owner(self):
        for f in ("src/factor_rotation/paper/entries.py", "src/factor_rotation/paper/learn.py", "deploy/run.sh", "src/factor_rotation/org.py"):
            out = self.judge([f])
            self.assertEqual(out["result"], "owner", f)
            self.assertIn("owner-only path", out["why"])
        self.assertEqual(self.merged(), [])

    def test_the_guards_own_protected_paths_still_hold(self):
        self.assertEqual(self.judge(["src/factor_rotation/paper/rules.py"])["result"], "owner")
        self.assertEqual(self.judge(["journal/paper/book.json"])["result"], "owner")

    def test_someone_elses_branch_failing_tests_or_a_worried_reviewer_all_wait_for_the_owner(self):
        self.assertEqual(self.judge(["src/factor_rotation/charts.py"], branch="feature/x")["result"], "owner")
        self.assertEqual(self.judge(["src/factor_rotation/charts.py"], tests=False)["result"], "owner")
        self.assertEqual(self.judge(["src/factor_rotation/charts.py"], review="concerns")["result"], "owner")
        self.assertEqual(self.merged(), [])

    def test_on_probation_a_clear_change_is_only_reported(self):
        out = self.judge(["src/factor_rotation/charts.py"])
        self.assertEqual((out["result"], self.merged()), ("would_merge", []))

    def test_off_probation_it_merges_inside_the_window_and_waits_outside_it(self):
        org._write(org.STATE / "ledger" / "merge-unlocked.json", "{}")
        self.assertEqual(self.judge(["src/factor_rotation/charts.py"], when="21:00")["result"], "waiting")
        self.assertEqual(self.merged(), [])
        self.assertEqual(self.judge(["src/factor_rotation/charts.py"], when="17:00")["result"], "merged")
        self.assertEqual(len(self.merged()), 1)

    def test_probation_ends_when_the_owner_has_merged_three_the_rule_cleared(self):
        for n in (1, 2, 3):
            org._append("merges", {"pr": n, "result": "would_merge"})
        states = {"1": "MERGED", "2": "MERGED", "3": "OPEN"}
        sh = lambda cmd, cwd=None, timeout=120: mock.Mock(returncode=0, stdout=json.dumps({"state": states[cmd[3]]}), stderr="")  # noqa: E731
        with mock.patch.object(org, "_sh", sh):
            self.assertTrue(org.on_probation())
            states["3"] = "MERGED"
            self.assertFalse(org.on_probation())


class LabFollowUp(OrgCase):
    def facts(self, pending, queued):
        state = {"pending": pending, "finished": [], "vault": {"sandbox_until": "2026-11-24", "vault_settled": 8, "vault_pending": 15}, "champion": None}
        with mock.patch.object(org, "lab_state", return_value=state), mock.patch.object(org, "queued_this_week", return_value=queued), \
             mock.patch.object(org, "_lab_md", return_value=""):
            return org.facts_next(at("21:45"))

    def test_an_agent_starts_only_when_the_queue_is_low_and_the_week_has_room(self):
        self.assertTrue(self.facts([], 0)["needed"])              # an empty queue is filled the same night
        self.assertTrue(self.facts(["a"], 4)["needed"])
        self.assertFalse(self.facts(["a", "b"], 4)["needed"])     # enough waiting for tonight's cycle
        self.assertFalse(self.facts([], org.LAB_WEEKLY)["needed"])  # the week's tries are used
        self.assertIn("at most 1 tonight", self.facts([], org.LAB_WEEKLY - 1)["text"])


class Tests(unittest.TestCase):
    def test_only_test_names_count_as_failures(self):
        tail = "test_a (mod.Case.test_a)\nRan 489 tests in 13.4s\n\nFAILED (failures=1)"
        self.assertEqual(org._failing(tail), {"test_a (mod.Case.test_a)"})


class Gate(OrgCase):
    def setUp(self):
        super().setUp()
        (org.REPLAYS / "exp_a").mkdir(parents=True)
        (org.REPLAYS / "exp_a" / "meta.json").write_text("{}")
        self.vault = {"vault_settled": 9, "vault_pending": 2, "sandbox_until": "2026-11-24", "vault_settled_keys": []}
        from factor_rotation.paper import lab
        for p in (mock.patch.object(lab, "vault_status", lambda root=None: self.vault),
                  mock.patch.object(org, "last_promotion", lambda: "2026-12-08")):
            p.start()
            self.addCleanup(p.stop)

    def test_one_finalist_at_a_time_and_only_a_real_experiment(self):
        org.nominate("exp_a", "micro features lift the take gap by about 30 bp")
        with self.assertRaises(ValueError):
            org.nominate("exp_a", "again")
        with self.assertRaises(ValueError):
            org.nominate("missing", "x")

    def test_the_gate_stays_closed_until_every_step_holds(self):
        org.nominate("exp_a", "h")
        g = org.gate("exp_a", date(2026, 12, 9))
        self.assertFalse(g["open"])
        self.assertEqual({c["name"]: c["ok"] for c in g["conditions"]},
                         {"nominated": True, "vault full": False, "vault look passed": None, "shadow run": None, "live version has its record": False})
        org._append("vault", {"at": "2026-12-20T10:00", "experiment": "exp_a", "passes": 15, "passed": True, "sandbox_until_after": "2026-12-18"})
        org._append("shadow", {"experiment": "exp_a", "sessions": 5})
        self.assertFalse(org.gate("exp_a", date(2026, 12, 15))["open"])   # the live version is six sessions old
        self.assertTrue(org.gate("exp_a", date(2026, 12, 23))["open"])

    def test_only_evaluation_opens_the_vault_and_only_when_it_is_full(self):
        org.nominate("exp_a", "h")
        with mock.patch.dict(os.environ, {"FR_ORG_RUN": "lab/plan"}), self.assertRaises(PermissionError):
            org.vault("exp_a")
        with mock.patch.dict(os.environ, {"FR_ORG_RUN": "evaluation/verdict"}), self.assertRaises(ValueError) as e:
            org.vault("exp_a")
        self.assertIn("needs 15", str(e.exception))

    def test_real_is_refused_while_the_gate_is_closed_and_not_shown_closes_the_nomination(self):
        org.nominate("exp_a", "h")
        with self.assertRaises(ValueError):
            org.verdict("exp_a", "real", "looks good", owner=True)
        self.assertFalse(org.verdict("exp_a", "needs-data", "", owner=True)["recorded"])
        self.assertIsNotNone(org.nomination())
        org.verdict("exp_a", "not-shown", "the margin is inside what 12 tries give by luck", owner=True)
        self.assertIsNone(org.nomination())


class Digest(OrgCase):
    def sent(self, text):
        org._write(org.STATE / "digest" / "2026-12-08.md", text)
        with mock.patch("factor_rotation.ops.notify", return_value=True) as n:
            org.send_digest(at("17:30"))
        return n.call_args[0][1]

    def test_a_short_clean_digest_goes_out_whole(self):
        self.assertEqual(self.sent("Assay 2026-12-08: nothing waiting.\n\nHealth\n- data: green"), "Assay 2026-12-08: nothing waiting.\n\nHealth\n- data: green")

    def test_figures_never_reach_the_phone(self):
        self.assertEqual(self.sent("Assay: one decision.\n\nBook\n- down $12,400 today"), "Assay: one decision.")
        self.assertIn("not sent here", self.sent("Account DU1234567 is down $900"))


if __name__ == "__main__":
    unittest.main()
