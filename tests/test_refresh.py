"""The dashboard's Refresh: the cached calendar, the quick bar pull, and what it may never write."""

import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import Future
from datetime import date
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal

from factor_rotation import bars, calendars, journal, market, screen
from factor_rotation.paper import broker
from factor_rotation.paper.broker import IBPaper


class Calendar(unittest.TestCase):
    """The paper jobs ask this calendar whether today is a session, so it has to agree with the library exactly."""

    def same(self, start, end):
        ours, theirs = calendars.NYSE.valid_days(start, end), mcal.get_calendar("XNYS").valid_days(start, end)
        self.assertEqual(list(ours), list(theirs), (start, end))

    def test_ranges_match_the_library(self):
        for start, end in [("2019-01-01", "2026-12-31"), ("2026-11-26", "2026-11-26"), ("2026-11-27", "2026-11-27"),
                           ("2026-11-07", "2026-11-08"), ("2025-12-24", "2026-01-02"), ("2018-01-01", "2018-01-02")]:
            self.same(date.fromisoformat(start), date.fromisoformat(end))

    def test_any_date_type_and_outside_the_cache(self):
        self.same("2026-11-02", "2026-11-13")
        self.same(pd.Timestamp("2026-11-02"), pd.Timestamp("2026-11-13"))
        self.same(date(2017, 12, 20), date(2018, 1, 10))
        self.same(date(2026, 11, 1), date(2035, 1, 31))

    def test_a_timestamp_late_in_the_day_still_counts_that_day(self):
        self.same(pd.Timestamp("2026-11-09 15:45"), pd.Timestamp("2026-11-10 23:00"))

    def test_journal_helpers(self):
        self.assertTrue(journal.is_trading_day(date(2026, 11, 10)))
        self.assertFalse(journal.is_trading_day(date(2026, 11, 26)))  # Thanksgiving
        self.assertEqual(journal.next_trading_day(date(2026, 11, 25)), date(2026, 11, 27))


def frame(days, closes, symbol="TEST"):
    closes = np.asarray(closes, float)
    return pd.DataFrame({"symbol": symbol, "date": pd.to_datetime(days), "open": closes, "high": closes, "low": closes,
                         "close": closes, "volume": 1e6})


DAYS = list(pd.bdate_range("2026-10-01", periods=30))


class Merge(unittest.TestCase):
    def setUp(self):
        self.stored = frame(DAYS[:-1], 100 + np.arange(29) * 0.1)

    def recent(self, last=120.0, shift=1.0):
        days = DAYS[-5:]
        closes = [*(self.stored.set_index("date").loc[days[:-1], "close"] * shift), last * shift]
        return frame(days, closes)

    def test_adds_todays_bar_and_keeps_the_history(self):
        merged = bars._merge_recent(self.recent(103.0), self.stored)
        self.assertEqual(len(merged), 30)
        self.assertEqual(merged["date"].iloc[-1], DAYS[-1])
        self.assertAlmostEqual(merged["close"].iloc[-1], 103.0)
        self.assertEqual(merged["date"].duplicated().sum(), 0)
        self.assertTrue(merged["date"].is_monotonic_increasing)

    def test_a_part_finished_day_is_replaced_not_duplicated(self):
        stored = frame(DAYS, 100 + np.arange(30) * 0.1)
        recent = frame(DAYS[-5:], [*stored["close"].iloc[-5:-1], 103.5])
        merged = bars._merge_recent(recent, stored)
        self.assertEqual(len(merged), 30)
        self.assertAlmostEqual(merged["close"].iloc[-1], 103.5)

    def test_a_dividend_that_rebased_old_prices_needs_the_full_history(self):
        self.assertIsNone(bars._merge_recent(self.recent(103.0, shift=0.99), self.stored))

    def test_rounding_is_not_an_adjustment(self):
        self.assertIsNotNone(bars._merge_recent(self.recent(103.0, shift=1.0005), self.stored))

    def test_no_days_in_common(self):
        self.assertIsNone(bars._merge_recent(frame([DAYS[-1]], [103.0]), self.stored))

    def test_a_pull_older_than_the_store_is_refused(self):
        self.assertIsNone(bars._merge_recent(frame(DAYS[:5], self.stored["close"].iloc[:5]), self.stored))

    def test_a_suspect_move_goes_to_the_full_pull(self):
        self.assertIsNone(bars._merge_recent(self.recent(160.0), self.stored))

    def test_an_index_can_jump_without_being_suspect(self):
        jump = self.recent(160.0).assign(symbol="VIX")
        self.assertIsNotNone(bars._merge_recent(jump, self.stored))


class CollectRecent(unittest.TestCase):
    def setUp(self):
        bars._read_cache.clear()

    def download(self, symbols):
        days = DAYS[-5:]
        pieces = {s: pd.DataFrame({c: closes for c in ("Open", "High", "Low", "Close", "Volume")}, index=days)
                  for s, closes in symbols.items()}
        return pd.concat(pieces, axis=1)

    def test_merges_what_lines_up_and_pulls_the_rest_in_full(self):
        stored = {s: frame(DAYS[:-1], 100 + np.arange(29) * 0.1, s) for s in ("AAA", "BBB")}
        reads = {bars.bars_path(s): df for s, df in stored.items()}
        written = {}
        closes = {s: [*df["close"].iloc[-4:], 103.0] for s, df in stored.items()}
        closes["BBB"] = [c * 1.05 for c in closes["BBB"]]
        with mock.patch("yfinance.download", return_value=self.download(closes)) as down, \
                mock.patch.object(bars.storage, "stamp", side_effect=lambda p: 1 if p in reads else None), \
                mock.patch.object(bars.storage, "read", side_effect=lambda p: reads[p]), \
                mock.patch.object(bars.storage, "write", side_effect=lambda df, p: written.__setitem__(p, df)), \
                mock.patch.object(bars, "collect", return_value={"failed": [], "suspect": []}) as full:
            out = bars.collect_recent(["AAA", "BBB"])
        self.assertEqual(down.call_count, 1)
        self.assertEqual(down.call_args.kwargs["period"], "5d")
        full.assert_called_once_with(["BBB"])
        self.assertEqual(out["full"], ["BBB"])
        self.assertEqual(list(written), [bars.bars_path("AAA")])
        self.assertEqual(len(written[bars.bars_path("AAA")]), 30)


    def test_a_name_yahoo_dropped_is_asked_for_again_before_a_full_pull(self):
        df = frame(DAYS[:-1], 100 + np.arange(29) * 0.1, "AAA")
        path = bars.bars_path("AAA")
        closes = {"AAA": [*df["close"].iloc[-4:], 103.0]}
        ok = self.download({"BBB": [1.0] * 5})
        with mock.patch("yfinance.download", side_effect=[ok, self.download(closes)]) as down, \
                mock.patch.object(bars.storage, "stamp", side_effect=lambda p: 1 if p == path else None), \
                mock.patch.object(bars.storage, "read", return_value=df), \
                mock.patch.object(bars.storage, "write") as write, \
                mock.patch.object(bars, "collect", return_value={"failed": [], "suspect": []}) as full:
            out = bars.collect_recent(["AAA"])
        self.assertEqual(down.call_count, 2)
        self.assertEqual(down.call_args_list[1].args[0], ["AAA"])
        full.assert_not_called()
        self.assertEqual(out["full"], [])
        write.assert_called_once()

    def test_collect_recent_aborts_after_probe_when_offline(self):
        syms = [f"S{i:02d}" for i in range(12)]
        with mock.patch("yfinance.download", return_value=pd.DataFrame()) as down, \
                mock.patch.object(bars, "collect") as full:
            out = bars.collect_recent(syms)
        self.assertEqual(down.call_count, 1)
        self.assertEqual(len(down.call_args.args[0]), 3)
        full.assert_not_called()
        self.assertEqual(out["full"], [])
        self.assertEqual(out["failed"], syms)

    def test_quotes_with_no_network_fail_at_once_and_are_not_retried(self):
        class DNSError(Exception):
            pass

        syms = [f"S{i:03d}" for i in range(bars.QUOTE_CHUNK + 5)]
        with mock.patch("yfinance.data.YfData.get_raw_json", side_effect=DNSError("no dns")) as get_json:
            out = bars._quotes(syms)
        self.assertEqual(out, {})
        self.assertEqual(get_json.call_count, 2)   # the two chunks, asked together: neither waits on the other

    def test_quote_chunks_are_joined_and_a_failed_chunk_costs_only_its_names(self):
        syms = [f"S{i:03d}" for i in range(bars.QUOTE_CHUNK * 2 + 5)]

        def answer(url, params, timeout):
            batch = params["symbols"].split(",")
            if batch[0] == f"S{bars.QUOTE_CHUNK:03d}":
                raise RuntimeError("dropped")
            return {"quoteResponse": {"result": [{"symbol": t} for t in batch]}}

        with mock.patch("yfinance.data.YfData.get_raw_json", side_effect=answer):
            out = bars._quotes(syms)
        self.assertEqual(sorted(out), [*syms[:bars.QUOTE_CHUNK], *syms[bars.QUOTE_CHUNK * 2:]])


def quote(symbol="AAA", price=103.0, day="2026-11-10", **over):
    stamp = pd.Timestamp(f"{day} 11:00", tz="America/New_York").timestamp()
    return {"symbol": symbol, "regularMarketOpen": 102.0, "regularMarketDayHigh": 104.0, "regularMarketDayLow": 101.0,
            "regularMarketPrice": price, "regularMarketVolume": 5e5, "regularMarketTime": int(stamp), **over}


class QuoteBar(unittest.TestCase):
    def test_a_full_quote(self):
        bar = bars._quote_bar("AAA", quote())
        self.assertEqual(bar["date"], pd.Timestamp("2026-11-10"))
        self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]), (102.0, 104.0, 101.0, 103.0, 5e5))

    def test_the_time_is_read_in_new_york(self):
        stamp = pd.Timestamp("2026-11-10 19:30", tz="America/New_York").timestamp()
        self.assertEqual(bars._quote_bar("AAA", quote(regularMarketTime=int(stamp)))["date"], pd.Timestamp("2026-11-10"))

    def test_the_range_holds_the_open_and_the_price(self):
        bar = bars._quote_bar("AAA", quote(regularMarketOpen=105.0, regularMarketDayLow=103.5))
        self.assertEqual((bar["high"], bar["low"]), (105.0, 103.0))

    def test_incomplete_quotes_are_refused(self):
        self.assertIsNone(bars._quote_bar("AAA", quote(regularMarketOpen=None)))
        self.assertIsNone(bars._quote_bar("AAA", quote(regularMarketPrice=0)))

    def test_an_index_without_volume_is_fine(self):
        q = quote("^VIX")
        del q["regularMarketVolume"]
        self.assertEqual(bars._quote_bar("VIX", q)["volume"], 0.0)

    def test_scaled_symbols_are_scaled(self):
        with mock.patch.dict(bars.SCALE, {"AAA": 0.1}):
            self.assertAlmostEqual(bars._quote_bar("AAA", quote())["close"], 10.3)


class MergeQuote(unittest.TestCase):
    TODAY = date(2026, 11, 10)

    def store(self, last):
        days = pd.bdate_range(end=last, periods=5)
        df = frame(days, [100.0, 101.0, 102.0, 101.5, 102.5], "AAA")
        df["date"] = df["date"].astype("datetime64[ms]")
        return df

    def bar(self, **kw):
        return bars._quote_bar("AAA", quote(**kw))

    def test_adds_todays_bar_after_yesterdays(self):
        stored = self.store("2026-11-09")
        merged = bars._merge_quote(self.bar(), stored, self.TODAY)
        self.assertEqual(len(merged), 6)
        self.assertEqual(merged["date"].iloc[-1], pd.Timestamp("2026-11-10"))
        self.assertEqual(merged.dtypes.to_dict(), stored.dtypes.to_dict())

    def test_replaces_a_part_finished_today(self):
        merged = bars._merge_quote(self.bar(), self.store("2026-11-10"), self.TODAY)
        self.assertEqual(len(merged), 5)
        self.assertEqual(merged["close"].iloc[-1], 103.0)

    def test_before_the_open_nothing_changes(self):
        stored = self.store("2026-11-09")
        self.assertIs(bars._merge_quote(self.bar(day="2026-11-09"), stored, self.TODAY), stored)

    def test_a_name_that_has_not_traded_today_is_left_alone(self):
        stored = self.store("2026-11-10")
        self.assertIs(bars._merge_quote(self.bar(day="2026-11-09"), stored, self.TODAY), stored)

    def test_a_store_more_than_a_session_behind_needs_the_short_pull(self):
        self.assertIsNone(bars._merge_quote(self.bar(), self.store("2026-11-06"), self.TODAY))
        self.assertIsNone(bars._merge_quote(self.bar(day="2026-11-09"), self.store("2026-11-06"), self.TODAY))

    def test_monday_follows_friday(self):
        merged = bars._merge_quote(self.bar(day="2026-11-09"), self.store("2026-11-06"), date(2026, 11, 9))
        self.assertEqual(len(merged), 6)

    def test_a_split_sized_move_needs_the_short_pull(self):
        self.assertIsNone(bars._merge_quote(self.bar(price=51.0), self.store("2026-11-09"), self.TODAY))

    def test_an_index_can_jump(self):
        stored = self.store("2026-11-09").assign(symbol="VIX")
        bar = {**self.bar(price=160.0), "symbol": "VIX"}
        self.assertEqual(len(bars._merge_quote(bar, stored, self.TODAY)), 6)


class CollectQuotes(unittest.TestCase):
    def setUp(self):
        bars._read_cache.clear()
        self.stored = frame(DAYS[:-1], 100 + np.arange(29) * 0.1, "AAA")
        self.reads = {bars.bars_path("AAA"): self.stored}

    def run_it(self, quotes):
        with mock.patch.object(bars, "_quotes", return_value=quotes), \
                mock.patch.object(bars.storage, "stamp", side_effect=lambda p: 1 if p in self.reads else None), \
                mock.patch.object(bars.storage, "read", side_effect=lambda p: self.reads[p]), \
                mock.patch.object(bars.storage, "write") as write, \
                mock.patch.object(bars, "datetime", wraps=bars.datetime) as clock, \
                mock.patch.object(bars, "collect_recent", return_value={"full": [], "failed": [], "suspect": []}) as recent:
            clock.now.return_value = pd.Timestamp(DAYS[-1]).to_pydatetime()
            out = bars.collect_quotes(["AAA"])
        return out, write, recent

    def test_a_good_quote_is_stored_with_no_pull(self):
        day = DAYS[-1].date().isoformat()
        out, write, recent = self.run_it({"AAA": quote(price=103.0, day=day)})
        write.assert_called_once()
        recent.assert_not_called()
        self.assertEqual(out["behind"], [])

    def test_when_the_quote_call_fails_every_name_takes_the_short_pull(self):
        out, write, recent = self.run_it({})
        write.assert_not_called()
        recent.assert_called_once_with(["AAA"])
        self.assertEqual(out["behind"], ["AAA"])


class CommissionWait(unittest.TestCase):
    def broker(self, reports):
        """A broker whose one fill gets its commission report after `reports` looks, or never when None."""
        from types import SimpleNamespace as N
        looks = {"n": 0}

        def fills():
            looks["n"] += 1
            ready = reports is not None and looks["n"] > reports
            return [N(execution=N(acctNumber="DU1", orderRef="r", side="BOT", shares=1.0, price=10.0, execId="e"),
                      contract=N(symbol="AAA"), time=None,
                      commissionReport=N(execId="e" if ready else "", commission=1.0 if ready else 0.0))]

        async def executions():
            return []

        p = IBPaper.__new__(IBPaper)
        p.s, p.ib = N(account="DU1"), N(fills=fills, reqExecutionsAsync=executions)
        return p, looks

    def test_does_not_wait_when_reports_are_in(self):
        p, _ = self.broker(0)
        started = time.perf_counter()
        out = asyncio.run(p.fills())
        self.assertLess(time.perf_counter() - started, 0.04)
        self.assertEqual(out[0]["commission"], 1.0)

    def test_waits_for_a_late_report(self):
        p, _ = self.broker(3)
        self.assertEqual(asyncio.run(p.fills())[0]["commission"], 1.0)

    def test_gives_up_on_a_report_that_never_comes(self):
        p, looks = self.broker(None)
        with mock.patch.object(broker, "COMMISSION_WAITS", 3):
            out = asyncio.run(p.fills())
        self.assertEqual(out[0]["commission"], 0.0)
        self.assertEqual(looks["n"], 4)

    def test_gives_up_on_a_gateway_that_never_answers(self):
        p, _ = self.broker(0)

        async def never():
            await asyncio.sleep(60)

        p.ib.reqExecutionsAsync = never
        with mock.patch.object(broker, "REQUEST_TIMEOUT", 0.05), self.assertRaises(TimeoutError):
            asyncio.run(p.fills())


class ReadCache(unittest.TestCase):
    def setUp(self):
        bars._read_cache.clear()

    def test_a_rewritten_file_is_read_again(self):
        with mock.patch.object(bars.storage, "stamp", side_effect=[1, 1, 2]), \
                mock.patch.object(bars.storage, "read", side_effect=["first", "second"]) as read:
            self.assertEqual([bars._read("p"), bars._read("p"), bars._read("p")], ["first", "first", "second"])
        self.assertEqual(read.call_count, 2)

    def test_a_missing_file(self):
        with mock.patch.object(bars.storage, "stamp", return_value=None):
            self.assertIsNone(bars._read("p"))


class NothingSaved(unittest.TestCase):
    """The research passes read the saved brief and screen, so a mid-day refresh must leave them alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for folder in ("briefs", "screens"):
            (self.root / folder).mkdir()
        (self.root / "briefs" / "2026-11-06.json").write_text(json.dumps({"as_of": "2026-11-06"}))
        (self.root / "screens" / "2026-11-09.json").write_text(json.dumps({"as_of": "2026-11-09", "built_at": "x", "candidates": []}))
        p = mock.patch.object(journal, "JOURNAL", self.root)
        p.start()
        self.addCleanup(p.stop)

    def files(self):
        return {str(f): f.read_bytes() for f in self.root.rglob("*") if f.is_file()}

    def build(self, newest, as_of=None):
        brief = {"as_of": str(newest), "built_at": "t", "bars_through": str(newest), "factor_pairs": []}
        with mock.patch.object(market, "_newest_bar", return_value=newest), \
                mock.patch.object(market, "_brief", return_value=brief) as saved, \
                mock.patch.object(journal, "build_brief", return_value=brief) as built, \
                mock.patch.object(screen, "build", return_value={"as_of": str(newest), "built_at": "t", "candidates": []}) as live, \
                mock.patch.object(market, "_live_pairs", side_effect=lambda b, d: b), \
                mock.patch.object(market, "_factors", return_value=[]), mock.patch.object(market, "_regime", return_value=[]), \
                mock.patch.object(market, "_flows", return_value=[]), \
                mock.patch.object(market, "_baskets", return_value=[]), mock.patch.object(market, "_earnings", return_value=[]), \
                mock.patch.object(market, "_latest_session", return_value=newest), \
                mock.patch.object(market, "_paper", return_value=[]):
            rows = market.build(as_of)
        return rows, saved, built, live

    def test_newer_bars_build_an_unsaved_brief_and_screen(self):
        before = self.files()
        rows, saved, built, live = self.build(date(2026, 11, 10))
        built.assert_called_once_with(date(2026, 11, 10), write=False)
        live.assert_called_once()
        saved.assert_not_called()
        self.assertEqual(rows[0]["as_of"], "2026-11-10")
        self.assertEqual(self.files(), before)

    def test_bars_no_newer_than_the_saved_brief_read_it(self):
        (self.root / "screens" / "2026-11-09.json").unlink()
        (self.root / "screens" / "2026-11-06.json").write_text(json.dumps({"as_of": "2026-11-06", "built_at": "x", "candidates": []}))
        _, saved, built, live = self.build(date(2026, 11, 6))
        built.assert_not_called()
        live.assert_not_called()
        saved.assert_called_once()

    def test_an_explicit_date_reads_that_nights_brief(self):
        _, saved, built, live = self.build(date(2026, 11, 10), as_of=date(2026, 11, 6))
        built.assert_not_called()
        saved.assert_called_once_with(date(2026, 11, 6))

    def test_build_brief_can_skip_the_write(self):
        empty = pd.DataFrame({"date": pd.to_datetime([]), "symbol": []})
        with mock.patch.object(journal, "load", return_value=empty), \
                mock.patch.object(journal, "symbol_technicals", return_value=pd.DataFrame({"symbol": []})), \
                mock.patch.object(journal, "factor_pair_technicals", return_value=pd.DataFrame()):
            journal.build_brief(date(2026, 11, 10), write=False)
            self.assertFalse((self.root / "briefs" / "2026-11-10.json").exists())
            journal.build_brief(date(2026, 11, 10))
            self.assertTrue((self.root / "briefs" / "2026-11-10.json").exists())


class Workers(unittest.TestCase):
    def test_no_pool_runs_here(self):
        self.assertIsNone(market._start(None, str))
        self.assertEqual(market._finish(None, lambda: "here"), "here")

    def test_a_pool_that_will_not_start_runs_here(self):
        broken = mock.Mock()
        broken.submit.side_effect = RuntimeError("broken")
        self.assertIsNone(market._start(broken, str))

    def test_a_worker_result_is_used(self):
        job = Future()
        job.set_result("worker")
        self.assertEqual(market._finish(job, lambda: "here"), "worker")

    def test_a_failed_worker_falls_back(self):
        job = Future()
        job.set_exception(RuntimeError("died"))
        self.assertEqual(market._finish(job, lambda: "here"), "here")


class Fit(unittest.TestCase):
    def test_matches_pandas(self):
        rng = np.random.default_rng(7)
        a = pd.Series(rng.normal(size=60))
        b = a * 0.8 + pd.Series(rng.normal(size=60))
        a[[3, 9]] = np.nan
        b[20] = np.nan
        both = a.notna() & b.notna()
        fit = screen._fit(a, b)
        self.assertEqual(fit["corr_60d"], round(float(a[both].corr(b[both])), 2))
        self.assertEqual(fit["beta_60d"], round(float(a[both].cov(b[both]) / b[both].var()), 2))

    def test_too_little_or_flat(self):
        self.assertIsNone(screen._fit(pd.Series(np.arange(20.0)), pd.Series(np.arange(20.0))))
        self.assertIsNone(screen._fit(pd.Series(np.arange(40.0)), pd.Series(np.ones(40))))


class CloseHistory(unittest.TestCase):
    """The baskets-only refresh lays today's quote over the stored closes in memory, by the rules the stored pull uses."""
    TODAY = DAYS[-1].date()

    def setUp(self):
        bars._read_cache.clear()
        bars._close_cache.clear()
        self.reads = {bars.bars_path("AAA"): frame(DAYS[:-1], 100 + np.arange(29) * 0.1, "AAA"),
                      bars.bars_path("BBB"): frame(DAYS, 50 + np.arange(30) * 0.1, "BBB")}

    def history(self, quotes):
        with mock.patch.object(bars.storage, "stamp", side_effect=lambda p: 1 if p in self.reads else None), \
                mock.patch.object(bars.storage, "read", side_effect=lambda p: self.reads[p]), \
                mock.patch.object(bars.storage, "write") as write, \
                mock.patch.object(bars, "datetime", wraps=bars.datetime) as clock:
            clock.now.return_value = pd.Timestamp(DAYS[-1]).to_pydatetime()
            out = bars.close_history(["AAA", "BBB", "CCC"], quotes)
        write.assert_not_called()
        return out

    def test_without_quotes_it_is_the_stored_closes(self):
        hist, waiting = self.history(None)
        self.assertEqual(set(hist), {"AAA", "BBB"})
        self.assertEqual(waiting, [])
        self.assertEqual(len(hist["AAA"][0]), 29)
        self.assertEqual(hist["AAA"][1][-1], self.reads[bars.bars_path("AAA")]["close"].iloc[-1])

    def test_a_quote_is_added_or_replaces_today_and_the_store_is_untouched(self):
        day = self.TODAY.isoformat()
        hist, waiting = self.history({"AAA": quote("AAA", price=103.0, day=day), "BBB": quote("BBB", price=53.5, day=day)})
        self.assertEqual(waiting, ["CCC"])
        days, px = hist["AAA"]
        self.assertEqual((len(days), days[-1], px[-1]), (30, np.datetime64(day), 103.0))
        days, px = hist["BBB"]
        self.assertEqual((len(days), days[-1], px[-1], px[-2]), (30, np.datetime64(day), 53.5, 52.8))
        self.assertEqual(self.reads[bars.bars_path("BBB")]["close"].iloc[-1], 52.9)

    def test_a_quote_that_cannot_be_placed_leaves_the_stored_closes_and_is_named(self):
        day = self.TODAY.isoformat()
        hist, waiting = self.history({"AAA": quote("AAA", price=40.0, day=day), "BBB": quote("BBB", price=53.5, day="2026-11-09")})
        self.assertEqual(waiting, ["AAA", "CCC"])   # a split-sized move; BBB's old quote is nothing new
        self.assertEqual(len(hist["AAA"][0]), 29)
        self.assertEqual(hist["BBB"][1][-1], 52.9)

    def test_it_agrees_with_what_the_stored_pull_writes(self):
        day = self.TODAY.isoformat()
        quotes = {"AAA": quote("AAA", price=103.0, day=day), "BBB": quote("BBB", price=53.5, day=day)}
        hist, _ = self.history(quotes)
        for s in ("AAA", "BBB"):
            merged = bars._merge_quote(bars._quote_bar(s, quotes[s]), self.reads[bars.bars_path(s)], self.TODAY)
            self.assertEqual(list(hist[s][1]), list(merged["close"]))
            self.assertEqual(list(hist[s][0]), list(merged["date"].to_numpy("datetime64[D]")))


class Baskets(unittest.TestCase):
    """The basket rows, checked against the plain pandas reading of the same closes."""

    def setUp(self):
        rng = np.random.default_rng(3)
        days = np.array([d.to_datetime64() for d in pd.bdate_range("2026-07-01", periods=80)], "datetime64[D]")
        walk = lambda start: start * np.cumprod(1 + rng.normal(0, 0.01, 80))  # noqa: E731
        self.hist = {"AAA": (days, walk(100)), "BBB": (days[10:], walk(50)[10:]), "HDG": (days, walk(200)), "NEW": (days[-3:], walk(20)[-3:])}
        self.lib = {"snapshot_at": "2026-07-01T16:00:00-04:00", "baskets": [
            {"id": "full", "name": "Full", "hedge": "HDG", "members": [{"symbol": "AAA", "why": "a"}, {"symbol": "BBB"}]},
            {"id": "thin", "name": "Thin", "hedge": "HDG", "hedge_change_pct": 0.5,
             "members": [{"symbol": "AAA"}, {"symbol": "NEW"}, {"symbol": "GONE", "change_pct": 1.25}]}]}

    def rows(self, **kw):
        with mock.patch.object(market, "basket_library", return_value=self.lib), \
                mock.patch.object(market.storage, "modified", return_value=None):
            return market._baskets(self.hist, **kw)

    def frame(self, names):
        return pd.concat({s: pd.Series(self.hist[s][1], index=pd.DatetimeIndex(self.hist[s][0])) for s in names}, axis=1).sort_index()

    def test_a_basket_with_every_bar_matches_pandas(self):
        rows = self.rows()
        b = next(r for r in rows if r["section"] == "basket" and r["id"] == "full")
        closes = self.frame(["AAA", "BBB", "HDG"])
        rets = closes.pct_change()
        spread = (rets[["AAA", "BBB"]].mean(axis=1, skipna=False) - rets["HDG"]).dropna()
        idx = (1 + spread).cumprod()
        w = idx.iloc[-50:]
        move = lambda s: round(float(closes[s].iloc[-1] / closes[s].iloc[-2] - 1) * 100, 2)  # noqa: E731
        self.assertEqual(b["today_pct"], round((move("AAA") + move("BBB")) / 2, 2))
        self.assertEqual(b["hedge_today_pct"], move("HDG"))
        self.assertEqual(b["ret_5d"], round(float(idx.iloc[-1] / idx.iloc[-6] - 1), 4))
        self.assertEqual(b["ret_20d"], round(float(idx.iloc[-1] / idx.iloc[-21] - 1), 4))
        self.assertEqual(b["z_50d"], round(float((idx.iloc[-1] - w.mean()) / w.std()), 2))
        self.assertEqual((b["missing_bars"], b["bars_through"]), (0, str(self.hist["AAA"][0][-1])))
        m = next(r for r in rows if r["section"] == "basket_member" and r["basket"] == "full" and r["symbol"] == "BBB")
        c = closes["BBB"].dropna()
        self.assertEqual(m["ret_20d"], round(float(c.iloc[-1] / c.iloc[-21] - 1), 4))

    def test_a_basket_missing_bars_shows_only_today(self):
        rows = self.rows()
        b = next(r for r in rows if r["section"] == "basket" and r["id"] == "thin")
        self.assertEqual((b["missing_bars"], b["ret_5d"], b["z_50d"], b["snapshot_at"]), (1, None, None, self.lib["snapshot_at"]))
        self.assertIsNotNone(b["today_pct"])   # the stored snapshot stands in for the name with no bars
        members = {r["symbol"]: r for r in rows if r["section"] == "basket_member" and r["basket"] == "thin"}
        self.assertEqual((members["GONE"]["change_pct"], members["GONE"]["bars_through"]), (1.25, None))
        self.assertEqual((members["NEW"]["ret_5d"], members["NEW"]["bars_through"]), (None, str(self.hist["NEW"][0][-1])))

    def test_the_quick_refresh_stamps_its_own_time(self):
        at = pd.Timestamp("2026-10-20 11:00", tz="America/New_York").to_pydatetime()
        self.assertEqual({r["snapshot_at"] for r in self.rows(snapshot_at=at) if r["section"] == "basket"}, {at.isoformat()})


class BasketsOnlyRefresh(unittest.TestCase):
    def setUp(self):
        from factor_rotation import serve
        self.serve = serve
        for name, value in (("_stored_at", 0.0), ("_basket_pull", 0.0), ("BASKET_STORE_WAIT", 0.0)):
            p = mock.patch.object(serve, name, value)
            p.start()
            self.addCleanup(p.stop)
        serve._behind_failed.clear()

    def test_it_answers_from_one_quote_and_stores_behind_the_answer(self):
        serve = self.serve
        with mock.patch.object(serve, "_basket_symbols", return_value=["AAA"]), \
                mock.patch.object(serve.bars, "pull_quotes", return_value={"AAA": quote()}) as pull, \
                mock.patch.object(serve.bars, "close_history", return_value=({"AAA": "closes"}, ["ZZZ"])) as hist, \
                mock.patch.object(serve.market, "_baskets", return_value=[{"section": "basket"}]) as rows, \
                mock.patch.object(serve.bars, "collect_quotes") as stored, \
                mock.patch.object(serve.threading, "Thread") as thread:
            out = serve.refresh_baskets()
        pull.assert_called_once_with(["AAA"])
        hist.assert_called_once_with(["AAA"], {"AAA": quote()})
        self.assertEqual(rows.call_args.args[0], {"AAA": "closes"})
        self.assertEqual((out["rows"], out["waiting"]), ([{"section": "basket"}], ["ZZZ"]))
        stored.assert_not_called()   # the answer never waits on a write
        self.assertIs(thread.call_args.kwargs["target"], serve._store_basket_quotes)

    def test_no_quotes_is_an_error_not_a_stale_answer(self):
        with mock.patch.object(self.serve, "_basket_symbols", return_value=["AAA"]), \
                mock.patch.object(self.serve.bars, "pull_quotes", return_value={}):
            self.assertRaises(RuntimeError, self.serve.refresh_baskets)

    def store(self, pulled, behind=()):
        serve = self.serve
        with mock.patch.object(serve.bars, "collect_quotes", return_value={"behind": list(behind), "failed": [], "suspect": []}) as stored, \
                mock.patch.object(serve.bars, "collect_recent", return_value={"full": [], "failed": [], "suspect": []}) as recent, \
                mock.patch.object(serve.market, "_baskets", return_value=[{"section": "basket"}]), \
                mock.patch.object(serve.localdash, "replace_sections") as page:
            serve._store_basket_quotes(["AAA"], {"AAA": quote()}, pulled)
        return stored, recent, page

    def test_storing_writes_the_bars_and_the_page(self):
        stored, recent, page = self.store(5.0)
        stored.assert_called_once_with(["AAA"], {"AAA": quote()}, pull_behind=False)
        recent.assert_not_called()
        page.assert_called_once_with([{"section": "basket"}])
        self.assertEqual(self.serve._stored_at, 5.0)

    def test_older_quotes_never_replace_newer_ones(self):
        self.serve._stored_at = 9.0   # a full refresh stored its quotes after this click pulled
        stored, _, page = self.store(5.0)
        stored.assert_not_called()
        page.assert_not_called()
        self.serve._stored_at, self.serve._basket_pull = 0.0, 7.0   # a later click is on its way
        stored, _, _ = self.store(5.0)
        stored.assert_not_called()

    def test_a_name_whose_pull_failed_is_not_pulled_again_on_every_refresh(self):
        serve = self.serve
        serve._behind_failed.clear()
        failed = {"full": [], "failed": ["SPLIT"], "suspect": []}
        with mock.patch.object(serve.bars, "collect_recent", return_value=failed) as recent:
            self.assertEqual(serve._pull_behind(["SPLIT"])["failed"], ["SPLIT"])
            self.assertEqual(serve._pull_behind(["SPLIT"])["failed"], ["SPLIT"])   # waiting its turn, and the page says so
        recent.assert_called_once_with(["SPLIT"])
        serve._behind_failed["SPLIT"] -= serve.BEHIND_RETRY
        with mock.patch.object(serve.bars, "collect_recent", return_value={"full": ["SPLIT"], "failed": [], "suspect": []}) as recent:
            self.assertEqual(serve._pull_behind(["SPLIT", "NEW"])["failed"], [])
        recent.assert_called_once_with(["SPLIT", "NEW"])
        self.assertEqual(serve._behind_failed, {})

    def test_when_the_quote_call_is_down_every_refresh_still_pulls_every_name(self):
        serve = self.serve
        serve._behind_failed.clear()
        fine = {"full": [], "failed": [], "suspect": []}
        with mock.patch.object(serve.bars, "collect_recent", return_value=fine) as recent:
            serve._pull_behind(["AAA", "BBB"])
            serve._pull_behind(["AAA", "BBB"])
        self.assertEqual(recent.call_count, 2)


class ReplaceSections(unittest.TestCase):
    def test_new_rows_take_the_place_of_the_old_and_nothing_else_moves(self):
        from factor_rotation import localdash
        old = [{"section": "meta"}, {"section": "basket", "v": 1}, {"section": "basket_member", "v": 1}, {"section": "paper"}]
        new = [{"section": "basket", "v": 2}, {"section": "basket_member", "v": 2}, {"section": "basket_member", "v": 3}]
        with mock.patch.object(localdash, "_local", {"market": old, "replays": None, "look": "ledger"}), \
                mock.patch.object(localdash, "_write_local") as write:
            self.assertTrue(localdash.replace_sections(new))
            self.assertEqual(localdash._local["market"], [{"section": "meta"}, *new, {"section": "paper"}])
            write.assert_called_once_with(localdash._local["market"], None, "ledger")

    def test_nothing_built_yet(self):
        from factor_rotation import localdash
        with mock.patch.object(localdash, "_local", None), mock.patch.object(localdash, "_write_local") as write:
            self.assertFalse(localdash.replace_sections([{"section": "basket"}]))
        write.assert_not_called()


class BarsPendingCli(unittest.TestCase):
    def test_pending_uses_default_five_year_duration_so_save_truncation_guard_accepts_it(self):
        from factor_rotation import cli, market
        from factor_rotation.paper import book
        baskets = {"baskets": [{"members": [{"symbol": "EXTRA1"}]}]}
        with mock.patch.object(cli.profiles, "is_smallcap", return_value=False), \
                mock.patch.object(cli, "bar_universe", return_value=["SPY"]), \
                mock.patch.object(market, "basket_library", return_value=baskets), \
                mock.patch.object(book, "symbols_held", return_value=["EXTRA2"]), \
                mock.patch.object(cli.bars, "collect", return_value={"symbols": 2, "failed": [], "suspect": []}) as collect, \
                mock.patch("builtins.print"):
            cli.main(["bars", "--pending"])
        collect.assert_called_once_with(["EXTRA1", "EXTRA2"], "5y")

    def test_pending_forwards_explicit_duration(self):
        from factor_rotation import cli, market
        from factor_rotation.paper import book
        baskets = {"baskets": [{"members": [{"symbol": "EXTRA1"}]}]}
        with mock.patch.object(cli.profiles, "is_smallcap", return_value=False), \
                mock.patch.object(cli, "bar_universe", return_value=["SPY"]), \
                mock.patch.object(market, "basket_library", return_value=baskets), \
                mock.patch.object(book, "symbols_held", return_value=[]), \
                mock.patch.object(cli.bars, "collect", return_value={"symbols": 1, "failed": [], "suspect": []}) as collect, \
                mock.patch("builtins.print"):
            cli.main(["bars", "--pending", "--duration", "3y"])
        collect.assert_called_once_with(["EXTRA1"], "3y")


if __name__ == "__main__":
    unittest.main()
