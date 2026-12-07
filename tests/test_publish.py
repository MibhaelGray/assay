import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factor_rotation import publish


class SiteUrl(unittest.TestCase):
    def test_https_and_ssh_remotes_give_the_pages_address(self):
        want = "https://owner.github.io/my-repo/"
        self.assertEqual(publish.site_url("https://github.com/Owner/my-repo.git"), want)
        self.assertEqual(publish.site_url("git@github.com:Owner/my-repo.git"), want)

    def test_the_stamp_goes_in_the_head_once(self):
        from datetime import datetime
        html = publish.stamp("<head></head><body></head>", datetime(2026, 11, 18, 9, 5))
        self.assertEqual(html.count("fr-published"), 1)
        self.assertIn('content="Nov 18, 9:05 AM CT"', html)


class OfflinePush(unittest.TestCase):
    def _run_with_push_error(self, stderr: str, returncode: int = 128):
        def fake_build(out_path: Path):
            out_path.write_text("<html><head></head><body>updated</body></html>")
            return {"market": "data through 2026-12-07"}

        def fake_git(*args: str, cwd: Path) -> str:
            if args[0] == "remote":
                return "https://github.com/Owner/my-repo.git"
            if args[0] == "config" and len(args) == 2:
                return "Tester"
            if args[0] == "log":
                return "tester@example.com"
            if args[0] == "push":
                raise subprocess.CalledProcessError(returncode, ["git", *args], output="", stderr=stderr)
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "publish.json"
            with mock.patch.object(publish, "STATE", state), \
                    mock.patch.object(publish.localdash, "build", side_effect=fake_build), \
                    mock.patch.object(publish, "_git", side_effect=fake_git):
                return publish.run(pull=False), state.exists()

    def test_offline_dns_failure_returns_cleanly_without_updating_state(self):
        err = "fatal: unable to access 'https://github.com/Owner/my-repo.git/': Could not resolve host: github.com\n"
        with self.assertLogs(publish.log, level="WARNING") as logs:
            info, state_written = self._run_with_push_error(err)
        self.assertFalse(info["pushed"])
        self.assertTrue(info["offline"])
        self.assertFalse(state_written)
        self.assertTrue(any("publish_push_offline" in m for m in logs.output))

    def test_auth_failure_still_raises_and_sanitizes_credentials(self):
        err = "remote: Permission to Owner/my-repo.git denied.\nfatal: unable to access 'https://user:secret@github.com/Owner/my-repo.git/': The requested URL returned error: 403\n"
        with self.assertLogs(publish.log, level="ERROR") as logs:
            with self.assertRaises(subprocess.CalledProcessError):
                self._run_with_push_error(err)
        joined = "\n".join(logs.output)
        self.assertIn("publish_push_failed", joined)
        self.assertNotIn("secret", joined)
        self.assertIn("://***@github.com", joined)


if __name__ == "__main__":
    unittest.main()
