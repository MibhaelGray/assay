"""`fr audit` (paper/audit.py): the derived columns, the tables, the cache key and who may run it."""

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import cli, meridian, passes, profiles
from factor_rotation.config import NY
from factor_rotation.paper import audit, dataset


def _frame(rows: list[dict]) -> pd.DataFrame:
    base = {"session": "2026-11-17", "pass": "morning", "direction": "long", "decision": "pass", "settled": True, "version": "v6",
            "te_status": "time", "vault": False, "kind": "stock", "name": "AAA"}
    f = pd.DataFrame([{**base, "id": f"V{i}", **r} for i, r in enumerate(rows)])
    return audit.derive(f)


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def patch(self, obj, name, value):
        self.enterContext(mock.patch.object(obj, name, value))

    def env(self, **values):
        self.enterContext(mock.patch.dict(os.environ, {k: v for k, v in values.items() if v is not None}))
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)

    def test_tradeable_entry_blanks_what_the_book_could_not_enter(self):
        f = _frame([
            {"pass": "night", "tradeable": False, "te_bps": 120.0, "te_path": "[40.0, 90.0, 120.0]"},     # enters at the open anyway
            {"pass": "midday", "tradeable": False, "te_bps": 300.0, "te_path": "[300.0, 300.0]"},         # could not be entered
            {"pass": "morning", "tradeable": True, "te_bps": -50.0, "te_path": "[-50.0]", "repeat_of": "V0"},
        ])
        assert f["te_bps"].tolist()[0] == 120.0 and np.isnan(f["te_bps"][1]) and f["te_bps"][2] == -50.0
        assert f["te_d1"][0] == 40.0 and f["te_after"][0] == 80.0
        assert np.isnan(f["te_d1"][2])                      # one close only: no "after the first day" to speak of
        assert f["tradeable"].tolist() == ["no", "no", "yes"]
        assert f["first_look"].tolist() == [True, True, False]


    def test_derived_buckets(self):
        f = _frame([
            {"direction": "short", "trend": "down", "ret_1d": 0.02, "atr_pct": 0.05, "rsi": 75, "m_fcf_yield": -0.1, "exit_reason": "stopped: 2.0 ATR"},
            {"direction": "long", "trend": "down", "ret_1d": 0.02, "atr_pct": 0.015, "rsi": 25, "m_fcf_yield": 0.04, "exit_reason": None},
        ])
        assert f["trend_dir"].tolist() == ["with trend", "against trend"]
        assert f["with_1d"].tolist() == ["fades", "follows"]
        assert f["atr_b"].tolist() == [">4.5%", "<2%"] and f["rsi_b"].tolist() == [">70", "<30"]
        assert f["fcf"].tolist() == ["burning", "profitable"]
        assert f["exit"].tolist()[0] == "stopped" and pd.isna(f["exit"].tolist()[1])


    def test_derive_copes_with_a_book_that_never_traded(self):
        f = audit.derive(pd.DataFrame([{"id": "V0", "session": "2026-12-08", "pass": "morning", "direction": "long", "decision": "take"}]))
        assert f["take"].tolist() == [True] and f["filled"].tolist() == [False] and f["exit"].isna().all()


    def test_select_keeps_unfinished_replays_and_the_vault_out(self):
        f = _frame([{"te_bps": 10.0}, {"te_bps": 20.0, "te_status": "open"}, {"te_bps": 30.0, "vault": True, "session": "2026-12-01"},
                    {"te_bps": 40.0, "settled": False}])
        assert audit.select(f, "settled")["id"].tolist() == ["V0", "V2"]
        assert audit.select(f, "settled", sandbox=True)["id"].tolist() == ["V0"]
        assert audit.select(f, "open")["id"].tolist() == ["V3"]
        assert audit.select(f, "all", where="te_bps >= 30")["id"].tolist() == ["V2", "V3"]


    def test_cut_splits_at_the_sandbox_line_and_counts_sessions(self):
        rows = [{"session": s, "vault": s > "2026-11-24", "direction": d, "te_bps": v, "spy_bps": spy}
                for s, spy in (("2026-11-17", 50), ("2026-11-18", -50), ("2026-11-25", 50), ("2026-11-27", -50))
                for d, v in (("long", 100.0 if s <= "2026-11-24" else -100.0), ("short", 10.0))]
        out = {r["direction"]: r for r in audit.cut(_frame(rows), ["direction"], min_n=1)}
        assert out["long"]["n"] == 4 and out["long"]["mean"] == 0 and out["long"]["sess+"] == "2/4"
        assert (out["long"]["sbx"], out["long"]["vault"]) == (100.0, -100.0)
        assert out["short"]["sess+"] == "4/4" and (out["short"]["spy_up"], out["short"]["spy_dn"]) == (10.0, 10.0)
        assert audit.cut(_frame(rows), ["direction"], min_n=5) == []


    def test_scan_ranks_the_column_that_sorts_results(self):
        rng = np.random.default_rng(7)
        rows = []
        for s in ("2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23"):
            for _ in range(20):
                x = float(rng.normal())
                rows.append({"session": s, "rsi": 50 + 10 * x, "atr_pct": float(rng.uniform(0.01, 0.06)), "te_bps": 100 * x + float(rng.normal()) * 20})
        top = audit.scan(_frame(rows), min_n=40)[0]
        assert top["column"] == "rsi" and top["agree"] == "5/5" and top["high"] > top["low"]


    def test_table_is_plain_fixed_width_text(self):
        text = audit.table([{"side": "long", "n": 3, "mean": 12.4}, {"side": "short", "n": 12, "mean": float("nan")}], "T")
        assert text.splitlines() == ["T", "side    n  mean", "long    3    12", "short  12     -"]
        assert audit.table([], "\n4. TAKES") == "4. TAKES: nothing to show"


    def test_lake_calls_a_feed_stale_when_its_newest_row_is_old(self):
        lake, cache = self.tmp / "meridian", self.tmp / "cache"
        lake.mkdir(), cache.mkdir()
        pd.DataFrame({"available_at": pd.to_datetime(["2026-12-03 21:30", "2026-11-30 21:30"], utc=True)}).to_parquet(lake / "edgar_424b5_forward.parquet")
        pd.DataFrame({"date": pd.to_datetime(["2026-12-07"])}).to_parquet(lake / "daily_recent.parquet")
        pd.DataFrame({"ticker": ["A"]}).to_parquet(lake / "security_master.parquet")
        self.patch(meridian, "cache_dir", lambda: lake)
        self.patch(audit, "_cache", lambda: cache)
        rows, note = audit.lake(now=datetime(2026, 12, 9, 1, 0, tzinfo=NY))
        state = {r["feed"]: (r["newest_row"], r["state"]) for r in rows}
        assert state == {"edgar_424b5_forward": ("2026-12-03", "STALE"), "daily_recent": ("2026-12-07", "ok"), "security_master": ("-", "no date")}
        assert "r2_changed" not in rows[0] and "--remote" in note
        (cache / "lake_remote.json").write_text(json.dumps({"at": "2026-12-09T01:00", "files": {
            "edgar_424b5_forward.parquet": {"changed": "2026-12-08 23:00", "newest": "2026-12-03"},
            "daily_recent.parquet": {"changed": "2026-12-08 23:00", "newest": "2026-12-08"}}}))
        rows, note = audit.lake(now=datetime(2026, 12, 9, 1, 0, tzinfo=NY))            # an earlier answer from R2 is shown, not asked again
        got = {r["feed"]: (r["state"], r["r2_newest_row"], r["r2_changed"]) for r in rows}
        assert got["edgar_424b5_forward"] == ("STALE", "2026-12-03", "2026-12-08 23:00")      # stale in the lake itself
        assert got["daily_recent"] == ("BEHIND R2", "2026-12-08", "2026-12-08 23:00") and "R2 asked" in note


    def test_a_departments_run_sees_the_sandbox_only(self):
        self.env(FR_ORG_RUN=None)
        assert audit.sandbox_only() is False
        self.env(FR_ORG_RUN="lab/plan")
        assert audit.sandbox_only() is True
        self.env(FR_ORG_RUN="evaluation/weekly")
        assert audit.sandbox_only() is False


    def test_a_research_pass_can_neither_run_the_audit_nor_read_what_it_keeps(self):
        for rule in ("Bash(uv run fr audit*)", "Bash(*fr audit*)", "Read(**/data/audits/**)", "Grep(**/data/audits/**)", "Glob(**/data/audits/**)"):
            assert rule in passes.DISALLOWED


    def test_cli_hands_the_audit_its_own_options(self):
        got = []
        self.patch(audit, "main", got.append)
        self.patch(profiles, "apply", lambda name: None)
        self.env(FR_PROFILE=None)
        cli.main(["audit", "cut", "fcf", "--side", "short"])
        cli.main(["--profile", "smallcap", "audit"])
        cli.main(["--profile=swing", "audit", "--sandbox"])
        assert got == [["cut", "fcf", "--side", "short"], [], ["--sandbox"]]


    def test_replays_compare_takes_on_shared_passes(self):
        def arm(name: str, takes: dict[str, list[str]]) -> None:
            d = self.tmp / name / "passes"
            d.mkdir(parents=True)
            for key, names in takes.items():
                ses, kind = key[:10], key[11:]
                d.joinpath(f"{key}.json").write_text(json.dumps({"proposals": [
                    {"session": ses, "pass": kind, "name": n, "direction": "long", "decision": "take" if n in names else "pass"} for n in ("AAA", "BBB")]}))

        arm("ctrl", {"2026-11-17-night": ["AAA"], "2026-11-18-night": ["AAA"], "2026-12-01-night": ["AAA"]})
        arm("new", {"2026-11-17-night": ["BBB"], "2026-11-18-night": ["AAA", "BBB"]})
        self.patch(profiles, "active", lambda: SimpleNamespace(replays_path=self.tmp, name="swing"))
        self.patch(audit, "sandbox_line", lambda: "2026-11-24")
        f = _frame([{"session": s, "pass": "night", "name": n, "te_bps": v} for s, n, v in (
            ("2026-11-17", "AAA", -100.0), ("2026-11-17", "BBB", 200.0), ("2026-11-18", "AAA", 50.0), ("2026-11-18", "BBB", 30.0))])
        text = audit.replays(f, "ctrl", "new")
        assert "2 shared passes" in text and "new minus ctrl: +165 bp" in text and "better in 2" in text
        assert "ctrl" in audit.replays(f) and "3" in audit.replays(f)              # no names: the saved replays are listed
        assert "1 shared passes up to 2026-11-24" not in audit.replays(f, "ctrl", sandbox=True)   # live has no takes here: nothing shared
        assert "3 shared passes" in audit.replays(f, "ctrl") and "2 shared passes up to 2026-11-24" in audit.replays(f, "ctrl", sandbox=True)


    def test_build_reads_the_cache_until_the_record_changes(self):
        folder, cache = self.tmp / "dataset", self.tmp / "cache"
        folder.mkdir(), cache.mkdir()
        row = {"id": "2026-11-17-P01", "session": "2026-11-17", "pass": "morning", "name": "AAA", "kind": "stock", "direction": "long",
               "decision": "take", "settled": True, "recorded_at": "2026-11-17T09:45:00-05:00", "version": "v6"}
        pd.DataFrame([row]).to_csv(folder / "verdicts.csv", index=False)
        calls = []

        def replays(df, bar, force=False):
            calls.append(bar)
            return pd.DataFrame([{"id": "2026-11-17-P01", "code": audit.CODE, "bar": bar, "final": True, "te_bps": 75.0, "te_status": "time", "te_path": "[75.0]"}])

        self.patch(dataset, "folder", lambda: folder)
        self.patch(audit, "_cache", lambda: cache)
        self.patch(audit, "_sessions", lambda: ["2026-11-17", "2026-11-18", "2026-11-25"])
        self.patch(audit, "sandbox_line", lambda: "2026-11-24")
        self.patch(audit, "_replays", replays)
        self.patch(audit, "_meridian", lambda df, force=False: pd.DataFrame())
        f = audit.build()
        assert f["te_bps"].tolist() == [75.0] and f["age"].tolist() == [3] and f["vault"].tolist() == [False]
        audit.build()
        assert calls == ["2026-11-25"]                                             # the second audit did no work
        self.patch(audit, "_sessions", lambda: ["2026-11-17", "2026-11-18", "2026-11-25", "2026-11-27"])
        assert audit.build()["age"].tolist() == [4] and calls == ["2026-11-25", "2026-11-27"]   # a new bar: rebuilt


    def test_report_runs_on_a_small_record(self):
        self.patch(audit, "folder", lambda: self.tmp)
        self.patch(audit, "sandbox_line", lambda: "2026-11-24")
        self.patch(audit, "stale", lambda: None)
        self.patch(audit, "lake", lambda remote=False, now=None: ([], ""))
        f = _frame([{"session": s, "vault": s > "2026-11-24", "direction": d, "decision": dec, "te_bps": v, "route": "earnings", "paper_bps": pb,
                     "pnl_usd": usd, "fill_status": None if np.isnan(pb) else "filled", "exit_reason": None if np.isnan(pb) else "time limit", "te_own_bps": v - 10, "age": 9}
                    for s in ("2026-11-17", "2026-11-25") for d in ("long", "short")
                    for dec, v, pb, usd in (("take", 80.0, 60.0, 120.0), ("pass", -20.0, float("nan"), float("nan")))])
        text = audit.report(f)
        assert "8 settled verdicts over 2 sessions" in text and "1 of these sessions are after it" in text
        assert "all closed" in text and "TAKES AGAINST PASSES" in text and "nothing to show" not in text
        assert "time limit  4   -10  -10" in text and "Takes so far: 4 filled, 0 not." in text      # made 60 against a plan worth 70
        assert "Sandbox only" in audit.report(f, sandbox=True) and "4 settled verdicts over 1 sessions" in audit.report(f, sandbox=True)
        assert len((self.tmp / "history.jsonl").read_text().splitlines()) == 1     # one headline kept, and not for the sandbox view


if __name__ == "__main__":
    unittest.main()
