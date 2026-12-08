"""Regression tests for database & dataset hygiene fixes (2026-12-06 audit).

    uv run --with pytest pytest tests/test_database_hygiene.py -q
"""

import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import pandas as pd

from factor_rotation import bars, earnings, storage, universe, watch
from factor_rotation.config import NY
from factor_rotation.paper import book, dataset, hits, learn, options, proposals
from test_three_pass import SUNDAY_NIGHT, Pass, verdict


class BarsTruncationGuard(unittest.TestCase):
    def test_save_refuses_to_overwrite_full_history_with_short_stub(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("factor_rotation.storage.settings") as st:
                st.return_value = mock.Mock(data_root=tmp)
                bars._read_cache.clear()
                days = pd.date_range("2026-09-01", periods=60, freq="B")
                full = pd.DataFrame({
                    "symbol": "AES", "date": days, "open": 15.0, "high": 15.5,
                    "low": 14.5, "close": 15.0, "volume": 1e6, "raw_close": 15.0,
                })
                self.assertTrue(bars._save("AES", full))
                # Incoming 1-row Yahoo glitch with a NEWER date must be refused
                stub = pd.DataFrame({
                    "symbol": "AES", "date": [pd.Timestamp("2026-12-04")], "open": 15.0, "high": 15.1,
                    "low": 14.9, "close": 15.0, "volume": 1e5, "raw_close": 15.0,
                })
                self.assertFalse(bars._save("AES", stub))
                stored = storage.read(bars.bars_path("AES"))
                self.assertEqual(len(stored), 60)


class HistoricalImmutability(unittest.TestCase):
    def test_default_plan_stamped_and_pre_v8_edgar_8k_catalyst_not_custom(self):
        # Historical 2026-12-03 pass verdict recorded with 3-day horizon before v8 raised HORIZON to 5
        old_p = {
            "id": "2026-12-03-P35", "session": "2026-12-03", "pass": "morning",
            "name": "CNM", "kind": "stock", "setup": "edgar_8k_catalyst", "direction": "long",
            "long": ["CNM"], "short": ["XLI"],
            "signal": {"hedge": "XLI", "numbers": {"atr_pct": 0.04}},
            "plan": {"horizon_days": 3, "stop": {"spread_pct": -6.0}},
        }
        _, def_plan = learn._default_legs_and_plan(old_p)
        self.assertEqual(def_plan["horizon_days"], 3)

        # New proposal with explicit stamped default_plan ignores later rules.HORIZON changes
        stamped_p = {**old_p, "session": "2026-12-08", "default_plan": {"horizon_days": 4, "stop": {"spread_pct": -6.0}}}
        _, def_plan2 = learn._default_legs_and_plan(stamped_p)
        self.assertEqual(def_plan2["horizon_days"], 4)

        # _from_screen stamps default_plan automatically
        cand = {"name": "AAA", "kind": "stock", "setup": "breakout", "direction": "long", "hedge": "SPY",
                "numbers": {"atr_pct": 0.03}}
        built = proposals._from_screen(cand, 1, {"session": "2026-12-07", "slot": "night", "live": True})
        self.assertEqual(built["default_plan"], built["plan"])

    def test_hits_loads_profile_benchmark_alongside_spy(self):
        loaded = []
        fake_prof = mock.Mock(benchmark="IWM")
        doc = {"session": "2026-12-07", "slot": "morning", "built_at": "2026-12-07T09:45:00-05:00",
               "listed": 1, "prices": {"AAA": 10.0, "IWM": 200.0},
               "hits": [{"name": "AAA", "kind": "stock", "setup": "turn", "direction": "long", "status": "listed",
                         "long": ["AAA"], "short": ["IWM"], "plan": {"horizon_days": 3, "stop": {"spread_pct": -4.0}}}]}
        with mock.patch("factor_rotation.profiles.active", return_value=fake_prof), \
                mock.patch("factor_rotation.bars.load", side_effect=lambda syms: loaded.extend(syms) or pd.DataFrame()):
            hits.rows(docs=[doc])
        self.assertIn("IWM", loaded)
        self.assertIn("SPY", loaded)

    def test_delisted_leg_marked_unpriced_instead_of_forever_open(self):
        # SPY trades through 2026-11-20, but NWE stops trading on 2026-11-16 (delisted mid-hold)
        spy_days = pd.to_datetime(["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"])
        nwe_days = pd.to_datetime(["2026-11-13", "2026-11-16"])
        px = pd.concat([
            pd.DataFrame({"symbol": "SPY", "date": spy_days, "open": 500.0, "close": 500.0, "raw_close": 500.0}),
            pd.DataFrame({"symbol": "NWE", "date": nwe_days, "open": 60.0, "close": 60.0, "raw_close": 60.0}),
        ], ignore_index=True)
        p = {
            "id": "2026-11-16-P19", "session": "2026-11-16", "pass": "night",
            "long": ["NWE"], "short": ["SPY"],
            "plan": {"horizon_days": 3, "stop": {"spread_pct": -3.0}},
        }
        marks = {"at": "2026-11-15T20:30:00-05:00", "prices": {"NWE": 60.0, "SPY": 500.0}}
        # Whether a day's bars are settled is read from the stored SPY file's own date: a checkout with no data/
        # has none, and this test is about the bars it was given.
        with mock.patch("factor_rotation.journal._bars_settled", return_value=True):
            res = learn._mark_outcome(p, px, None, today=date(2026, 12, 6), marks=marks)
        self.assertEqual(res["status"], "unpriced")
        self.assertIn("NWE", res["note"])


class DatasetHygiene(Pass):
    def test_unfilled_take_does_not_populate_filled_trade_columns(self):
        from factor_rotation.paper import entries
        from test_paper_book import DAY

        self.screen("night", "AAA")
        self.record("night", SUNDAY_NIGHT, verdict("AAA", 1))
        # Simulate an order sent in entries/<day>.json + synced fills/<day>.json with ZERO fills
        book._write(entries.path(DAY), {
            **entries._blank(DAY),
            "handled": ["night"],
            "trades": [{
                "id": f"{DAY}-S01", "book": "dynamic", "source": f"proposal {DAY}-P01",
                "proposal_id": f"{DAY}-P01", "conviction": 3, "name": "AAA", "setup": "breakout",
                "direction": "long", "why": "test", "wrong_if": "drops", "entry_date": DAY.isoformat(),
                "horizon_days": 3, "stop": {"spread_pct": -3.0}, "notional": 10000,
                "legs": [{"symbol": "AAA", "side": "long", "shares": 100, "ref_price": 100.0}],
            }],
        })
        book._write(book.ROOT / "fills" / f"{DAY}.json", {"session": DAY.isoformat(), "fills": [], "positions": {}})
        rows = dataset.rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["fill_status"], "unfilled")
        self.assertEqual(r["notional_planned"], 10000.0)
        for col in ("trade_id", "trade_state", "entry_date", "notional_usd", "pnl_usd", "commission_usd", "fills", "filled_structure"):
            self.assertIsNone(r[col], f"{col} should be None on unfilled take")

    def test_v7_judge_meta_and_reports_none_when_unmatched(self):
        m, e = dataset._judge_meta({"kind": "stock"}, "v7", {"judge_model": "claude-fable-5-2", "judge_effort": "high"})
        self.assertEqual((m, e), ("claude-sonnet-5-5", "medium"))
        m2, e2 = dataset._judge_meta({"kind": "stock"}, "v6", {"judge_model": "claude-fable-5-2", "judge_effort": "high"})
        self.assertEqual((m2, e2), ("claude-fable-5-2", "high"))
        cache = dataset._Cache()
        agents_path = dataset.journal.JOURNAL / "research" / "agents" / "2026-11-09-night.json"
        agents_path.parent.mkdir(parents=True, exist_ok=True)
        agents_path.write_text(json.dumps({"runs": [{"agents": [{"names": ["BBB"], "report": "hello"}]}]}))
        self.assertIsNone(cache.reports("2026-11-09", "night", "AAA"))
        self.assertEqual(cache.reports("2026-11-09", "night", "BBB"), 5)


class CrossDayFillDedup(unittest.TestCase):
    def test_save_fills_skips_exec_ids_already_recorded_on_earlier_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "paper"
            with mock.patch.object(book, "ROOT", root):
                old_fill = {"exec_id": "E1", "order_ref": "T1|AAA", "symbol": "AAA", "side": "BOT", "shares": 10, "price": 100.0}
                new_fill = {"exec_id": "E2", "order_ref": "T2|BBB", "symbol": "BBB", "side": "BOT", "shares": 5, "price": 50.0}
                book._save_fills(date(2026, 12, 3), [old_fill])
                res = book._save_fills(date(2026, 12, 4), [old_fill, new_fill])
                self.assertEqual([f["exec_id"] for f in res["fills"]], ["E2"])


class EarningsAndOptionsAndWatch(unittest.TestCase):
    def test_earnings_symbols_covers_smallmid_and_foreign_and_caps_due(self):
        syms = set(earnings.symbols())
        # Spot-check that both smallmid and foreign stock lists are included
        sample_sm = next(iter(universe.SMALLMID_STOCKS))
        sample_for = next(iter(universe.FOREIGN_STOCKS))
        self.assertIn(sample_sm, syms)
        self.assertIn(sample_for, syms)
        due = earnings._due(sorted(syms), {}, {}, date(2026, 12, 6))
        self.assertLessEqual(len(due), earnings.MAX_PER_NIGHT)

    def test_options_rv20_respects_storage_data_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("factor_rotation.storage.settings") as st:
                st.return_value = mock.Mock(data_root=tmp)
                days = pd.date_range("2026-10-01", periods=30, freq="B")
                closes = [100.0 + (i % 3) for i in range(30)]
                df = pd.DataFrame({"symbol": "ZZZ", "date": days, "open": closes, "high": closes, "low": closes, "close": closes, "volume": 1e5})
                storage.write(df, bars.bars_path("ZZZ"))
                px, rv = options._rv20("ZZZ", date(2026, 12, 1))
                self.assertEqual(px, closes[-1])
                self.assertIsNotNone(rv)
                self.assertGreater(rv, 0)

    def test_watch_unhandled_passes_alerts_after_20m(self):
        now = datetime(2026, 12, 2, 10, 30, tzinfo=NY)
        prop_doc = {"session": "2026-12-02", "passes": [{"pass": "morning", "at": "2026-12-02T10:01:00-05:00"}]}
        with mock.patch.dict("os.environ", {"FR_PAPER_ACCOUNT": "DU123"}), \
                mock.patch("factor_rotation.paper.entries.venue", return_value="regular"), \
                mock.patch("factor_rotation.paper.entries.entry_session", return_value=date(2026, 12, 2)), \
                mock.patch("factor_rotation.paper.proposals.load", return_value=prop_doc), \
                mock.patch("factor_rotation.paper.entries.load", return_value={"handled": ["night"]}):
            alerts = watch.unhandled_passes(now)
            self.assertEqual(len(alerts), 1)
            self.assertIn("morning", alerts[0][1])

        with mock.patch.dict("os.environ", {"FR_PAPER_ACCOUNT": "DU123"}), \
                mock.patch("factor_rotation.paper.entries.venue", return_value="regular"), \
                mock.patch("factor_rotation.paper.entries.entry_session", return_value=date(2026, 12, 2)), \
                mock.patch("factor_rotation.paper.proposals.load", return_value=prop_doc), \
                mock.patch("factor_rotation.paper.entries.load", return_value={"handled": ["night", "morning"]}):
            self.assertEqual(watch.unhandled_passes(now), [])

    def test_profiles_apply_syncs_caps_earnings_and_halt_paths(self):
        from factor_rotation import caps, profiles

        try:
            profiles.apply("smallcap")
            self.assertEqual(book.HALT, Path("journal_smallcap/paper/HALT"))
            self.assertEqual(caps.PATH, Path("journal_smallcap/reference/market_caps.json"))
            self.assertEqual(earnings.PATH, Path("journal_smallcap/reference/earnings.json"))
        finally:
            profiles.apply("swing")
            self.assertEqual(book.HALT, Path("journal/paper/HALT"))
            self.assertEqual(caps.PATH, Path("journal/reference/market_caps.json"))
            self.assertEqual(earnings.PATH, Path("journal/reference/earnings.json"))


if __name__ == "__main__":
    unittest.main()
