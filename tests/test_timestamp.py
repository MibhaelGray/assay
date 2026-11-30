import json
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from factor_rotation import passes, timestamp


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class PassRecordIsCommittedAsThePassEnds(unittest.TestCase):
    """A checkout with a journal, and a bare repo standing in for GitHub."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.remote, self.repo = Path(tmp.name) / "remote.git", Path(tmp.name) / "repo"
        git("init", "-q", "--bare", "-b", "main", str(self.remote), cwd=Path(tmp.name))
        git("init", "-q", "-b", "main", str(self.repo), cwd=Path(tmp.name))
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
            git("config", k, v, cwd=self.repo)
        self.journal = self.repo / "journal"
        self.write("journal/paper/book.json", "{}")
        self.write("src/code.py", "x = 1\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-q", "-m", "start", cwd=self.repo)
        git("remote", "add", "origin", str(self.remote), cwd=self.repo)
        git("push", "-q", "-u", "origin", "main", cwd=self.repo)
        env = mock.patch.dict("os.environ", {"FR_PASS_COMMIT": "1"})
        env.start()
        self.addCleanup(env.stop)

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def a_pass(self) -> None:
        self.write("journal/paper/proposals/2026-11-30.json", json.dumps({"passes": [{"pass": "morning"}]}))
        self.write("journal/paper/pass_reviews/2026-11-30.json", "{}")
        self.write("journal/research/2026-11-30-morning.md", "note\n")
        self.write("journal/screens/live/2026-11-30-morning.json", "{}")

    def files_in(self, rev: str, cwd: Path | None = None) -> set[str]:
        return set(git("show", "--name-only", "--format=", rev, cwd=cwd or self.repo).split())

    def test_the_record_is_committed_and_pushed(self):
        self.a_pass()
        out = timestamp.commit(date(2026, 11, 30), "morning", self.journal)
        self.assertTrue(out["pushed"])
        self.assertEqual(out["commit"], git("rev-parse", "--short=10", "HEAD", cwd=self.repo))
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), git("rev-parse", "main", cwd=self.remote))
        self.assertEqual(self.files_in("main", self.remote), {
            "journal/paper/proposals/2026-11-30.json", "journal/paper/pass_reviews/2026-11-30.json",
            "journal/research/2026-11-30-morning.md", "journal/screens/live/2026-11-30-morning.json"})
        self.assertIn("2026-11-30: morning pass", git("log", "-1", "--format=%s", cwd=self.repo))

    def test_only_what_a_pass_writes_is_committed(self):
        # The order job's files, an edit in progress and something the owner has staged all stay as they were.
        self.a_pass()
        self.write("journal/paper/entries/2026-11-30.json", "{}")
        self.write("src/code.py", "x = 2\n")
        self.write("src/new.py", "y = 1\n")
        git("add", "src/new.py", cwd=self.repo)
        timestamp.commit(date(2026, 11, 30), "morning", self.journal)
        self.assertFalse(any(f.startswith(("src/", "journal/paper/entries")) for f in self.files_in("HEAD")))
        self.assertEqual(git("diff", "--cached", "--name-only", cwd=self.repo), "src/new.py")   # still staged, not committed
        self.assertEqual(git("diff", "--name-only", cwd=self.repo), "src/code.py")              # still an unstaged edit
        self.assertIn("?? journal/paper/entries/", git("status", "--porcelain", cwd=self.repo))

    def test_nothing_new_makes_no_commit(self):
        before = git("rev-parse", "HEAD", cwd=self.repo)
        self.assertEqual(timestamp.commit(date(2026, 11, 30), "morning", self.journal), {"commit": None})
        self.a_pass()
        timestamp.commit(date(2026, 11, 30), "morning", self.journal)
        after = git("rev-parse", "HEAD", cwd=self.repo)
        self.assertNotEqual(before, after)
        self.assertEqual(timestamp.commit(date(2026, 11, 30), "morning", self.journal), {"commit": None})
        self.assertEqual(after, git("rev-parse", "HEAD", cwd=self.repo))

    def test_a_refused_push_keeps_the_commit_and_never_pulls(self):
        # Someone else pushed first: the commit stays local for the nightly job, and the checkout is not rebased.
        other = self.repo.parent / "other"
        git("clone", "-q", str(self.remote), str(other), cwd=self.repo.parent)
        for k, v in (("user.name", "Other"), ("user.email", "other@example.com"), ("commit.gpgsign", "false")):
            git("config", k, v, cwd=other)
        (other / "README").write_text("hi\n")
        git("add", "-A", cwd=other)
        git("commit", "-q", "-m", "theirs", cwd=other)
        git("push", "-q", cwd=other)
        self.a_pass()
        with self.assertLogs(timestamp.log, "WARNING"):
            out = timestamp.commit(date(2026, 11, 30), "morning", self.journal)
        self.assertFalse(out["pushed"])
        self.assertTrue(out["push_error"])
        self.assertEqual(out["commit"], git("rev-parse", "--short=10", "HEAD", cwd=self.repo))
        self.assertFalse((self.repo / "README").exists())

    def test_switched_off_or_outside_a_checkout_it_does_nothing(self):
        self.a_pass()
        with mock.patch.dict("os.environ", {"FR_PASS_COMMIT": "0"}):
            self.assertIn("skipped", timestamp.commit(date(2026, 11, 30), "morning", self.journal))
        self.assertIn("?? journal/paper/proposals/", git("status", "--porcelain", cwd=self.repo))
        with tempfile.TemporaryDirectory() as bare:
            with mock.patch.object(timestamp, "_git", wraps=timestamp._git) as calls:
                out = timestamp.commit(date(2026, 11, 30), "morning", Path(bare))
            self.assertIn("skipped", out)
            self.assertEqual(len(calls.call_args_list), 1)

    def test_a_merge_in_progress_is_left_alone(self):
        self.a_pass()
        (self.repo / ".git" / "MERGE_HEAD").write_text(git("rev-parse", "HEAD", cwd=self.repo) + "\n")
        self.assertIn("skipped", timestamp.commit(date(2026, 11, 30), "morning", self.journal))

    def test_git_failing_never_raises(self):
        self.a_pass()
        for broke in (subprocess.TimeoutExpired("git", 60), OSError("no git")):
            with mock.patch.object(timestamp, "_git", side_effect=broke), self.assertLogs(timestamp.log, "WARNING"):
                self.assertIn("error", timestamp.commit(date(2026, 11, 30), "morning", self.journal))


class ThePassRunnerCommitsOnlyARealRecordedPass(unittest.TestCase):
    def run_pass(self, shadow: bool, recorded: bool) -> tuple[dict, mock.Mock]:
        from datetime import datetime

        from factor_rotation import journal
        from factor_rotation.config import NY

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jroot = root / "journal"
            (jroot / "paper" / "proposals").mkdir(parents=True)
            now = datetime(2026, 11, 30, 9, 50, tzinfo=NY)

            def claude(cmd, **kw):
                if recorded:   # the pass records while it runs
                    (Path(kw["env"]["FR_JOURNAL_DIR"]) / "paper" / "proposals" / "2026-11-30.json").write_text(
                        json.dumps({"passes": [{"pass": "morning"}]}))
                return mock.Mock(stdout=json.dumps({"result": "done", "num_turns": 3}), stderr="")

            with mock.patch.object(journal, "JOURNAL", jroot), \
                    mock.patch.object(passes, "LOGS", root / "logs"), \
                    mock.patch.object(passes, "DRAFTS", root / "drafts"), \
                    mock.patch.object(passes, "SHADOW", root / "shadow"), \
                    mock.patch.object(passes, "binary", return_value="/bin/echo"), \
                    mock.patch.object(passes, "_keep", return_value=None), \
                    mock.patch.object(passes.subprocess, "run", side_effect=claude), \
                    mock.patch.object(passes.timestamp, "commit", return_value={"commit": "abc", "pushed": True}) as commit, \
                    mock.patch.object(passes, "datetime") as dt, \
                    mock.patch.dict("os.environ", {"FR_CLAUDE_TOKEN": "tok"}):
                dt.now.return_value = now
                return passes._run("morning", shadow=shadow), commit

    def test_a_recorded_pass_is_committed_and_the_log_says_so(self):
        out, commit = self.run_pass(shadow=False, recorded=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["committed"], {"commit": "abc", "pushed": True})
        self.assertEqual(commit.call_args.args[:2], (date(2026, 11, 30), "morning"))

    def test_a_pass_that_did_not_record_is_not_committed(self):
        out, commit = self.run_pass(shadow=False, recorded=False)
        self.assertFalse(out["ok"])
        commit.assert_not_called()

    def test_a_shadow_pass_is_never_committed(self):
        out, commit = self.run_pass(shadow=True, recorded=True)
        self.assertNotIn("committed", out)
        commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
