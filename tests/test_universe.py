import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from factor_rotation import earnings, smallmid, universe
from factor_rotation.config import NY


class Tiers(unittest.TestCase):
    """The wider swing tier reaches the screen, bars and hedges, and nothing else."""

    def test_the_wide_tier_reaches_the_screen_and_the_bars(self):
        self.assertGreater(len(universe.INDEX_STOCKS), 500)
        self.assertTrue(set(universe.INDEX_STOCKS) <= set(universe.screen_universe()))
        self.assertTrue(set(universe.INDEX_STOCKS) <= set(universe.bar_universe()))
        self.assertFalse(set(universe.INDEX_STOCKS) & set(universe.CONSTITUENTS))

    def test_big_us_listed_foreign_companies_are_screened(self):
        self.assertIn("TSM", universe.FOREIGN_STOCKS)
        self.assertTrue(set(universe.FOREIGN_STOCKS) <= set(universe.screen_universe()))
        self.assertTrue(all(universe.INDEX_STOCK_INFO[s]["usd_volume_20d"] >= 20_000_000 for s in universe.FOREIGN_STOCKS))

    def test_the_small_mid_tier_is_screened_and_tagged(self):
        self.assertGreater(len(universe.SMALLMID_STOCKS), 100)
        self.assertTrue(set(universe.SMALLMID_STOCKS) <= set(universe.screen_universe()))
        self.assertTrue(set(universe.SMALLMID_STOCKS) <= set(universe.bar_universe()))
        self.assertFalse(set(universe.SMALLMID_STOCKS) & set(universe.CONSTITUENTS))
        self.assertFalse(set(universe.SMALLMID_STOCKS) & set(universe.ETFS))
        for s in universe.SMALLMID_STOCKS:
            info = universe.INDEX_STOCK_INFO[s]
            self.assertGreaterEqual(info["usd_volume_60d"], smallmid.KEEP_FLOOR, s)
            self.assertTrue(smallmid.KEEP_CAP[0] <= info["market_cap"] <= smallmid.KEEP_CAP[1], s)
            self.assertEqual(universe.cap_tier(s, "stock"), "smallmid")
        self.assertEqual(universe.cap_tier("NVDA", "stock"), "large_mid")
        self.assertEqual(universe.cap_tier("SPY", "etf"), "etf_basket")
        self.assertEqual(universe.cap_tier("SPY", "own"), "etf_basket")           # the judge's own idea on a fund
        self.assertEqual(universe.cap_tier("AI semis", "basket"), "etf_basket")
        self.assertEqual(universe.cap_tier("NOTLISTED", "own"), "large_mid")

    def test_the_added_industry_funds_are_in_the_fund_list(self):
        self.assertTrue(set(universe.MORE_INDUSTRIES) <= set(universe.ETFS))

    def test_every_factor_pair_leg_is_a_fund_the_brief_loads(self):
        for p in universe.FACTOR_PAIRS:
            self.assertIn(p.long, universe.idea_universe(), p.name)
            self.assertIn(p.short, universe.idea_universe(), p.name)


class SmallMidList(unittest.TestCase):
    """What gets a name into the small/mid tier, and the looser bar that keeps it there (smallmid.py)."""

    def row(self, symbol, cap, name=None, industry="Semiconductors"):
        return {"symbol": symbol, "name": name or f"{symbol} Inc. Common Stock", "cap": cap, "country": "United States",
                "sector": "Technology", "industry": industry}

    def vol(self, usd60, price=20.0, sessions=250, usd20=None):
        return {"price": price, "sessions": sessions, "usd_volume_60d": usd60, "usd_volume_20d": usd20 or usd60}

    def build(self, rows, vols, now=None, have=frozenset()):
        return smallmid.build(today=date(2026, 11, 28), rows=rows, vols=lambda symbols: {s: vols[s] for s in symbols if s in vols},
                              now=now or {}, have=set(have))

    def test_the_band_the_floor_the_price_and_the_history(self):
        rows = [self.row("GOOD", 1.5e9), self.row("BIG", 11e9), self.row("TINY", 500e6), self.row("THIN", 1e9),
                self.row("CHEAP", 1e9), self.row("NEW", 1e9), self.row("HELD", 1e9), self.row("NOBARS", 1e9)]
        vols = {"GOOD": self.vol(20e6, usd20=12e6), "BIG": self.vol(90e6), "TINY": self.vol(90e6), "THIN": self.vol(14e6),
                "CHEAP": self.vol(90e6, price=4.5), "NEW": self.vol(90e6, sessions=150), "HELD": self.vol(90e6)}
        doc, change = self.build(rows, vols, have={"HELD"})
        self.assertEqual(list(doc["stocks"]), ["GOOD"])                 # the 60-session median decides, not the 20
        self.assertEqual(change["added"], ["GOOD"])
        self.assertEqual(doc["stocks"]["GOOD"]["index"], "smallmid")
        self.assertEqual(doc["stocks"]["GOOD"]["added"], "2026-11-28")

    def test_funds_trusts_shells_and_other_securities_are_left_out(self):
        rows = [self.row("REIT", 1e9, industry="Real Estate Investment Trusts"), self.row("SPAC", 1e9, industry="Blank Checks"),
                self.row("WARR", 1e9, name="Thing Corp. Warrants"), self.row("PREF", 1e9, name="Thing Corp. 6% Preferred Stock"),
                self.row("FUND", 1e9, name="Thing Income Fund"), self.row("AB.C", 1e9), self.row("ADR", 1e9, name="Thing Ltd. American Depositary Shares"),
                self.row("TRUSTCO", 1e9, name="TrustCo Bank Corp Common Stock")]
        doc, _ = self.build(rows, {r["symbol"]: self.vol(90e6) for r in rows})
        self.assertEqual(list(doc["stocks"]), ["TRUSTCO"])

    def test_a_name_in_the_list_stays_on_the_looser_bar_and_keeps_its_date(self):
        steady = ["KA", "KB", "KC", "KD"]                                # enough stayers that the rebuild isn't refused
        now = {s: {"index": "smallmid", "added": "2026-10-01"} for s in ("SLIPPED", "GREW", "FADED", "GONE", "JOINED", *steady)}
        rows = [self.row("SLIPPED", 2e9), self.row("GREW", 11e9), self.row("FADED", 2e9), self.row("JOINED", 2e9), self.row("FRESH", 2e9),
                self.row("LARGE", 11e9), *(self.row(s, 2e9) for s in steady)]
        vols = {"SLIPPED": self.vol(12e6), "GREW": self.vol(40e6), "FADED": self.vol(9e6), "JOINED": self.vol(40e6), "FRESH": self.vol(12e6),
                "LARGE": self.vol(40e6), **{s: self.vol(40e6) for s in steady}}
        doc, change = self.build(rows, vols, now=now, have={"JOINED"})
        self.assertEqual(sorted(doc["stocks"]), ["GREW", *steady, "SLIPPED"])     # $12M and $11B keep a name; neither gets one in
        self.assertEqual(doc["stocks"]["SLIPPED"]["added"], "2026-10-01")
        self.assertEqual(change["added"], [])
        self.assertEqual(set(change["left"]), {"FADED", "GONE", "JOINED"})
        self.assertIn("$9M", change["left"]["FADED"])

    def test_a_rebuild_that_would_gut_the_list_is_refused(self):
        now = {s: {"index": "smallmid"} for s in "ABCDEFGHIJ"}
        with self.assertRaises(ValueError):
            self.build([self.row("A", 2e9)], {"A": self.vol(40e6)}, now=now)

    def test_a_short_listing_is_a_bad_reply(self):
        with mock.patch.object(smallmid, "listing", lambda: [self.row("GOOD", 1.5e9)]), self.assertRaises(ValueError):
            smallmid.build(now={}, have=set())


class EarningsRotation(unittest.TestCase):
    """Yahoo refuses after about 500 quick calls, so the wide tier is pulled a slice a night."""

    def setUp(self):
        self.core = ["AAA", "BBB"]
        self.wide = [f"W{i:03d}" for i in range(400)]
        for name, value in (("INDEX_STOCKS", self.wide), ("_core", lambda: set(self.core))):
            p = mock.patch.object(earnings, name, value)
            p.start()
            self.addCleanup(p.stop)

    def due(self, kept, pulled, today=date(2026, 11, 12)):
        return earnings._due(self.core + self.wide, kept, pulled, today)

    def test_core_every_night_and_the_wide_tier_capped(self):
        todo = self.due({}, {})
        self.assertEqual(todo[:2], self.core)
        self.assertEqual(len(todo), 2 + earnings.WIDE_PER_NIGHT)

    def test_a_report_near_today_jumps_the_queue_and_the_stalest_come_next(self):
        kept = {s: [{"date": "2026-12-20"}] for s in self.wide}
        pulled = {s: "2026-11-11" for s in self.wide}
        pulled["W399"] = "2026-11-01"                                  # pulled longest ago
        kept["W398"] = [{"date": "2026-11-18"}]                        # reports inside ten days
        todo = self.due(kept, pulled)
        self.assertEqual(todo[2:4], ["W398", "W399"])

    def test_a_name_that_fails_keeps_its_dates_and_names_not_pulled_are_kept(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "earnings.json"
        old = {s: [{"date": "2026-12-20"}] for s in [*self.core, *self.wide]}
        path.write_text(json.dumps({"names": old, "pulled": {s: "2026-11-11" for s in old}}))
        rows = [{"date": "2027-02-01"}]
        with mock.patch.object(earnings, "PATH", path), mock.patch.object(earnings, "symbols", lambda: self.core + self.wide), \
                mock.patch.object(earnings, "_dates", lambda s: None if s == "BBB" else rows):
            out = earnings.pull(sleep=lambda s: None, now=datetime(2026, 11, 12, 19, 0, tzinfo=NY))
        doc = json.loads(path.read_text())
        self.assertEqual(out["failed"], ["BBB"])
        self.assertEqual(doc["names"]["BBB"], old["BBB"])              # the last good dates stay
        self.assertEqual(doc["names"]["AAA"], rows)
        self.assertEqual(len(doc["names"]), 402)                       # names not pulled tonight are kept
        self.assertEqual(sum(v.startswith("2026-11-12") for v in doc["pulled"].values()), 1 + earnings.WIDE_PER_NIGHT)

    def test_pull_aborts_after_probe_when_offline_without_sleeping_or_rewriting(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "earnings.json"
        old_raw = json.dumps({"pulled_at": "2026-11-11T19:00:00-05:00",
                              "names": {s: [{"date": "2026-12-20"}] for s in [*self.core, *self.wide]},
                              "pulled": {s: "2026-11-11" for s in [*self.core, *self.wide]}})
        path.write_text(old_raw)
        sleeps = []
        with mock.patch.object(earnings, "PATH", path), \
                mock.patch.object(earnings, "symbols", lambda: self.core + self.wide), \
                mock.patch.object(earnings, "_dates", return_value=None) as ask:
            out = earnings.pull(sleep=sleeps.append, now=datetime(2026, 11, 12, 19, 0, tzinfo=NY))
        self.assertEqual(ask.call_count, 3)
        self.assertEqual(sleeps, [])
        self.assertTrue(out["offline"])
        self.assertEqual(len(out["failed"]), 2 + earnings.WIDE_PER_NIGHT)
        self.assertEqual(path.read_text(), old_raw)                    # existing file left untouched on offline abort


class MarketCaps(unittest.TestCase):
    """caps.py: the market value of every stock in the universe, refreshed by hand about monthly."""

    ROWS = [{"symbol": "AAA", "cap": 5e9}, {"symbol": "BRK/B", "cap": 1.2e12}, {"symbol": "ZERO", "cap": 0.0}]

    def build(self, want, ask=lambda s: None, now=None, rows=None):
        from factor_rotation import caps
        return caps.build(today=date(2026, 11, 29), rows=self.ROWS if rows is None else rows, ask=ask, want=want, now=now or {})

    def test_a_share_class_is_matched_and_a_name_the_listing_lacks_is_asked_of_yahoo(self):
        with mock.patch("factor_rotation.caps.MIN_COVER", 0):
            doc, change = self.build(["AAA", "BRK B", "YYY"], ask=lambda s: 7e9 if s == "YYY" else None)
        self.assertEqual(doc["caps"]["BRK B"], {"cap": 1200000000000, "as_of": "2026-11-29", "source": "nasdaq"})
        self.assertEqual(doc["caps"]["YYY"]["source"], "yahoo")
        self.assertEqual(change["from_yahoo"], ["YYY"])

    def test_a_name_nobody_values_keeps_its_last_value_and_its_date(self):
        old = {"caps": {"ZERO": {"cap": 9, "as_of": "2026-10-30", "source": "nasdaq"}}}
        with mock.patch("factor_rotation.caps.MIN_COVER", 0):
            doc, change = self.build(["AAA", "ZERO", "NEW"], now=old)
        self.assertEqual(doc["caps"]["ZERO"]["as_of"], "2026-10-30")
        self.assertEqual((change["kept_old"], change["missing"]), (["ZERO"], ["NEW"]))

    def test_a_thin_pull_is_refused(self):
        with self.assertRaises(ValueError):
            self.build(["AAA", "B", "C", "D"])

    def test_a_fund_a_basket_and_a_pair_have_no_market_value(self):
        from factor_rotation import caps
        doc = {"caps": {"AAA": {"cap": 5}, "SPY": {"cap": 6}}}
        self.assertEqual(caps.of("AAA", "stock", doc), 5)
        self.assertEqual([caps.of("SPY", k, doc) for k in ("etf", "basket", "factor")], [None, None, None])
        self.assertIsNone(caps.of("ZZZ", "stock", doc))

    BARS = [("2026-11-16", 50.0, 50.0), ("2026-11-17", 55.0, 55.0), ("2026-11-27", 100.0, 100.0)]

    def test_a_value_is_scaled_to_the_day_before_the_verdict_by_the_price_change(self):
        from factor_rotation import caps
        self.assertEqual(caps.on_day(1000, "2026-11-29", "2026-11-18", self.BARS), 550)     # 55 then, 100 when pulled
        self.assertEqual(caps.on_day(1000, "2026-11-29", "2026-11-30", self.BARS), 1000)
        self.assertEqual(caps.on_day(1000, None, "2026-11-18", self.BARS), 1000)            # pull date unknown: as it is
        self.assertEqual(caps.on_day(1000, "2026-11-29", "2026-11-18", None), 1000)

    def test_a_split_between_the_two_days_is_not_a_price_change(self):
        from factor_rotation import caps
        # a 2-for-1 split on 11-20: the raw close halves, the adjusted close doesn't
        split = [("2026-11-17", 50.0, 100.0), ("2026-11-27", 60.0, 60.0)]
        self.assertEqual(caps.price_ratio(split, "2026-11-18", "2026-11-29"), (50.0 / 60.0, True))

    def test_old_verdicts_are_looked_up_and_share_changes_are_counted(self):
        import pandas as pd

        from factor_rotation import caps
        px = pd.DataFrame({"symbol": "AAA", "date": pd.to_datetime([b[0] for b in self.BARS]),
                           "close": [b[1] for b in self.BARS], "raw_close": [b[2] for b in self.BARS]})
        doc = {"caps": {"AAA": {"cap": 1000, "as_of": "2026-11-29"}}}
        verdicts = [{"name": "AAA", "kind": "stock", "session": "2026-11-18"}, {"name": "AAA", "kind": "stock", "session": "2026-11-17"},
                    {"name": "AAA", "kind": "stock", "session": "2026-11-30", "market_cap": 1000},     # stamped: not looked up
                    {"name": "SPY", "kind": "etf", "session": "2026-11-18"}, {"name": "ZZZ", "kind": "stock", "session": "2026-11-18"}]
        out, change = caps.build_past(verdicts, shares=lambda n, s, a: 0.9, px=px, doc=doc)
        self.assertEqual(out["caps"], {"AAA": {"2026-11-17": 450, "2026-11-18": 495}})   # 10% fewer shares then
        self.assertEqual((change["with_share_history"], change["not_in_the_pull"]), (1, ["ZZZ"]))
        out, change = caps.build_past(verdicts, shares=lambda n, s, a: None, px=px, doc=doc)
        self.assertEqual((out["caps"]["AAA"]["2026-11-18"], out["price_only"]), (550, ["AAA"]))
        self.assertEqual(caps.past_of("AAA", "2026-11-18", out), 550)


if __name__ == "__main__":
    unittest.main()
