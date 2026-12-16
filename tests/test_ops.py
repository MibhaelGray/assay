import gzip
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import pandas as pd

from factor_rotation import ops
from factor_rotation.config import NY


def _write_bars(root: Path, symbol: str, dates: list[date]) -> None:
    p = root / "bars_daily" / f"symbol={symbol.replace(' ', '_')}.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame({
        "symbol": [symbol] * len(dates),
        "date": pd.to_datetime(dates),
        "open": [10.0] * len(dates),
        "high": [11.0] * len(dates),
        "low": [9.0] * len(dates),
        "close": [10.5] * len(dates),
        "volume": [1000] * len(dates),
        "raw_close": [10.5] * len(dates),
    })
    df.to_parquet(p, index=False)


class TestOpsLogs(unittest.TestCase):
    def test_detects_recent_traceback_and_skips_old_one(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            (log_dir / "nightly.log").write_text(
                "2026-11-10 18:00:00 INFO old ok\n"
                "Traceback (most recent call last):\n"
                "  File 'a.py', line 1\n"
                "ValueError: ancient\n"
                "2026-11-29 12:00:00 INFO recent ok\n"
            )
            (log_dir / "paper-enter.log").write_text(
                "2026-11-29 10:00:00 INFO start\n"
                "Traceback (most recent call last):\n"
                "  File 'entries.py', line 99\n"
                "RuntimeError: boom\n"
                "2026-11-29 10:01:00 ERROR factor_rotation.paper.entries bad fill\n"
            )
            found = ops.check_logs(now, log_dir=log_dir, days=2)
            keys = {f["key"] for f in found}
            self.assertNotIn("log:traceback:nightly.log", keys)
            self.assertIn("log:traceback:paper-enter.log", keys)
            self.assertIn("log:error:paper-enter.log", keys)
            tb = next(f for f in found if f["key"] == "log:traceback:paper-enter.log")
            self.assertIn("RuntimeError: boom", tb["detail"])

    def test_ignores_yfinance_error_in_bars_log(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            (log_dir / "bars.log").write_text(
                "2026-11-29 16:00:00,123 ERROR yfinance ['FOO']: possibly delisted\n"
            )
            self.assertEqual(ops.check_logs(now, log_dir=log_dir, days=2), [])


class TestOpsPasses(unittest.TestCase):
    def test_flags_failed_refused_and_slow_passes(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "2026-11-28-night.json").write_text(json.dumps({
                "pass": "night",
                "shadow": False,
                "started": "2026-11-28T20:30:00-05:00",
                "minutes": 125.0,
                "ok": True,
                "refused": ["Bash: echo bad"],
            }))
            (d / "2026-11-28-morning.json").write_text(json.dumps({
                "pass": "morning",
                "shadow": False,
                "started": "2026-11-28T09:45:00-05:00",
                "minutes": 40.0,
                "ok": False,
                "error": "timeout",
            }))
            (d / "2026-11-28-shadow.json").write_text(json.dumps({
                "pass": "morning",
                "shadow": True,
                "started": "2026-11-28T09:45:00-05:00",
                "ok": False,
            }))
            found = ops.check_passes(now, pass_logs_dir=d, days=3)
            keys = {f["key"] for f in found}
            self.assertEqual(keys, {
                "passlog:refused:2026-11-28-night",
                "passlog:slow:2026-11-28-night",
                "passlog:failed:2026-11-28-morning",
            })


class TestOpsBarsAndCaps(unittest.TestCase):
    def test_detects_missing_and_stale_bars(self):
        sessions = [date(2026, 11, d) for d in (20, 23, 24, 25, 27)]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_bars(root, "SPY", sessions)
            _write_bars(root, "AAPL", sessions)
            _write_bars(root, "DELIST", sessions[:2])  # 3 sessions behind SPY
            found = ops.check_bars(symbols=["SPY", "AAPL", "DELIST", "GONE"], data_dir=root, stale_sessions=3)
            by_key = {f["key"]: f for f in found}
            self.assertEqual(by_key["bars:missing"]["symbols"], ["GONE"])
            self.assertEqual(by_key["bars:stale"]["symbols"], ["DELIST"])
            self.assertIn("DELIST", by_key["bars:stale"]["sources"])

    def test_clean_bars_return_empty(self):
        sessions = [date(2026, 11, d) for d in (20, 23, 24, 25, 27)]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_bars(root, "SPY", sessions)
            _write_bars(root, "AAPL", sessions)
            self.assertEqual(ops.check_bars(symbols=["SPY", "AAPL"], data_dir=root, stale_sessions=3), [])

    def test_caps_missing_and_stale(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        doc = {"as_of": "2026-09-01", "caps": {"AAPL": {"cap": 3e12, "as_of": "2026-09-01"}}}
        found = ops.check_caps(now, want=["AAPL", "MSFT"], cap_doc=doc, stale_days=45)
        keys = {f["key"] for f in found}
        self.assertEqual(keys, {"caps:missing", "caps:stale"})


class TestOpsEntriesAndBackup(unittest.TestCase):
    def test_entries_aggregates_recent_warnings(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "2026-11-27.json").write_text(json.dumps({
                "runs": [
                    {"warnings": ["no quote for DV", "2026-11-27-S01 LI: spread wider than 0.5%, so the trade queues for 8:35 AM CT."]},
                    {"warnings": ["no quote for DV"]},
                ]
            }))
            (d / "2026-11-10.json").write_text(json.dumps({
                "runs": [{"warnings": ["old warning"]}]
            }))
            found = ops.check_entries(now, entries_dir=d, days=3)
            self.assertEqual(len(found), 1)
            self.assertIn("no quote for DV (2x)", found[0]["detail"])
            self.assertNotIn("spread wider", found[0]["detail"])
            self.assertNotIn("old warning", found[0]["detail"])

    def test_backup_staleness(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            bak_dir = Path(td) / "bak"
            (data_dir / "bars_daily").mkdir(parents=True)
            (bak_dir / "bars_daily").mkdir(parents=True)
            src = data_dir / "bars_daily" / "symbol=SPY.parquet"
            dst = bak_dir / "bars_daily" / "symbol=SPY.parquet"
            src.write_bytes(b"new")
            dst.write_bytes(b"old")
            old_ts = (now - timedelta(days=6)).timestamp()
            new_ts = now.timestamp()
            os.utime(dst, (old_ts, old_ts))
            os.utime(src, (new_ts, new_ts))
            found = ops.check_backup(now, backup_dir=bak_dir, data_dir=data_dir, max_age_days=4)
            self.assertEqual([f["key"] for f in found], ["backup:stale"])


class TestOpsWatchdog(unittest.TestCase):
    def test_flags_stale_watch_state(self):
        now = datetime(2026, 11, 29, 17, 0, tzinfo=NY)
        with tempfile.TemporaryDirectory() as td:
            clock = Path(td) / "clock.json"
            clock.write_text("{}")
            ws = Path(td) / "watch.json"
            ws.write_text(json.dumps({"checked_at": (now - timedelta(minutes=40)).isoformat()}))
            with mock.patch.object(ops.watch, "failed_jobs", return_value=[]), \
                 mock.patch.object(ops.watch, "stopped_clock", return_value=[]), \
                 mock.patch.object(ops.watch, "missing_passes", return_value=[]), \
                 mock.patch.object(ops.watch, "missing_close", return_value=[]), \
                 mock.patch.object(ops.watch, "stuck_closing", return_value=[]), \
                 mock.patch.object(ops.watch, "refused_quotes", return_value=[]):
                found = ops.check_watchdog(now, watch_state=ws, clock_path=clock)
            self.assertEqual([f["key"] for f in found], ["watchdog:stale"])


class TestOpsGuard(unittest.TestCase):
    def test_allows_small_plumbing_and_universe_list_edits(self):
        res = ops.guard(
            files=["src/factor_rotation/edgar.py", "src/factor_rotation/smallmid_stocks.json", "tests/test_edgar.py"],
            changed_lines=45,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["violations"], [])
        self.assertEqual(len(res["notes"]), 1)

    def test_blocks_protected_system_broker_env_and_journal(self):
        for bad in [
            ".claude/skills/swing-pass/SKILL.md",
            "deploy/passes/night.txt",
            "src/factor_rotation/paper/broker.py",
            "src/factor_rotation/paper/rules.py",
            "src/factor_rotation/paper/proposals.py",
            "src/factor_rotation/paper/versions.py",
            "PROJECT.md",
            "journal/paper/book.json",
            ".env",
            ".env.paper",
        ]:
            res = ops.guard(files=[bad], changed_lines=5)
            self.assertFalse(res["ok"], f"expected {bad} to be blocked")

    def test_screen_code_requires_opt_in_flag(self):
        blocked = ops.guard(files=["src/factor_rotation/screen.py"], changed_lines=10)
        self.assertFalse(blocked["ok"])
        allowed = ops.guard(files=["src/factor_rotation/screen.py"], changed_lines=10, allow_screen=True)
        self.assertTrue(allowed["ok"])

    def test_blocks_oversized_diff(self):
        res = ops.guard(files=["src/factor_rotation/edgar.py"], changed_lines=300, max_lines=250)
        self.assertFalse(res["ok"])
        self.assertIn("exceeds ops cap", res["violations"][0])


class TestOpsNotify(unittest.TestCase):
    def test_loads_fr_vars_from_dotenv_and_calls_watch_send(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text('FR_TEST_OPS_DUMMY="hello"\nOTHER_VAR=ignored\n')
            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(ops.watch, "send", return_value=True) as send_mock:
                os.environ.pop("FR_TEST_OPS_DUMMY", None)
                os.environ.pop("OTHER_VAR", None)
                ok = ops.notify("Assay ops", "PR ready", env_path=env_file)
                self.assertTrue(ok)
                self.assertEqual(os.environ.get("FR_TEST_OPS_DUMMY"), "hello")
                self.assertNotIn("OTHER_VAR", os.environ)
                send_mock.assert_called_once_with("Assay ops", "PR ready")
                os.environ.pop("FR_TEST_OPS_DUMMY", None)


class TestOpsRotateLogs(unittest.TestCase):
    def test_rotates_oversized_log_into_gzip_and_shifts_generations(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            big = log_dir / "publish.log"
            small = log_dir / "watch.log"
            small.write_text("small log\n")

            big.write_bytes(b"gen-1\n" * 100)
            res1 = ops.rotate_logs(log_dir=log_dir, max_bytes=200, keep=2)
            self.assertEqual([r["name"] for r in res1["rotated"]], ["publish.log"])
            self.assertFalse(big.exists())
            self.assertTrue(small.exists())
            self.assertEqual(gzip.decompress((log_dir / "publish.log.1.gz").read_bytes()), b"gen-1\n" * 100)

            big.write_bytes(b"gen-2\n" * 100)
            ops.rotate_logs(log_dir=log_dir, max_bytes=200, keep=2)
            self.assertEqual(gzip.decompress((log_dir / "publish.log.1.gz").read_bytes()), b"gen-2\n" * 100)
            self.assertEqual(gzip.decompress((log_dir / "publish.log.2.gz").read_bytes()), b"gen-1\n" * 100)

            big.write_bytes(b"gen-3\n" * 100)
            ops.rotate_logs(log_dir=log_dir, max_bytes=200, keep=2)
            self.assertEqual(gzip.decompress((log_dir / "publish.log.1.gz").read_bytes()), b"gen-3\n" * 100)
            self.assertEqual(gzip.decompress((log_dir / "publish.log.2.gz").read_bytes()), b"gen-2\n" * 100)
            self.assertFalse((log_dir / "publish.log.3.gz").exists())
            self.assertEqual(ops.check_logs(datetime(2026, 12, 16, 17, 0, tzinfo=NY), log_dir=log_dir), [])

    def test_skips_symlinks_and_handles_missing_dir(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            target = log_dir / "real.txt"
            target.write_bytes(b"x" * 500)
            (log_dir / "linked.log").symlink_to(target)
            res = ops.rotate_logs(log_dir=log_dir, max_bytes=100, keep=2)
            self.assertEqual(res["rotated"], [])
            self.assertTrue(target.exists())

            missing = ops.rotate_logs(log_dir=log_dir / "nope", max_bytes=100, keep=2)
            self.assertEqual(missing["rotated"], [])
            self.assertIn("no logs over", ops.format_rotation(missing))

    def test_restores_original_log_if_compression_fails(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            big = log_dir / "publish.log"
            payload = b"important\n" * 50
            big.write_bytes(payload)
            with mock.patch.object(ops.shutil, "copyfileobj", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    ops.rotate_logs(log_dir=log_dir, max_bytes=100, keep=2)
            self.assertTrue(big.exists())
            self.assertEqual(big.read_bytes(), payload)
            self.assertEqual(list(log_dir.glob(".*")), [])


if __name__ == "__main__":
    unittest.main()
