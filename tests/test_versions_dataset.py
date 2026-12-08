"""System versions (paper/versions.py) and the verdict table (paper/dataset.py).

    uv run python -m unittest tests.test_versions_dataset
"""

import csv
import os
import unittest
from unittest import mock

from factor_rotation import passes
from factor_rotation.paper import dataset, spreads, versions
from test_paper_book import DAY
from test_three_pass import SUNDAY_NIGHT, Pass, verdict


def hits_names():
    from factor_rotation.paper import hits
    return hits.NAMES


class Labels(unittest.TestCase):
    def test_everything_before_conviction_v2_is_one_bucket_and_v6_starts_on_11_30(self):
        self.assertEqual([versions.label(s) for s in ("2026-11-09", "2026-11-27", "2026-11-29", "2026-11-30", "2026-12-02", "2026-12-03", "2026-12-06", "2026-12-07", "2026-12-08", "2027-01-04")],
                         ["pre-v5", "pre-v5", "pre-v5", "v6", "v6", "v7", "v7", "v8", "v9", "v9"])
        self.assertEqual([v["label"] for v in versions.VERSIONS], ["pre-v5", "v5", "v6", "v7", "v8", "v9"])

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


class Tradeable(unittest.TestCase):
    """spreads.verdict: whether a verdict could have been entered, the same rule for takes and passes."""
    P = {"pass": "night", "long": ["AAA"], "short": ["HHH"]}

    @staticmethod
    def look(books, ok=True, limit=0.005, why=None):
        r = {"limit": limit, "gateway_ok": ok, "books": books, "missing": {}}
        return {**r, "why": why} if why else r

    def doc(self, at=None, nxt=None):
        return {"passes": {"night": {k: v for k, v in (("at_pass", at), ("next_open", nxt)) if v}}}

    def test_a_take_settles_it_by_its_own_fill(self):
        wide = self.doc(self.look({"AAA": [99, 101], "HHH": [100, 100.1]}))
        self.assertEqual(spreads.verdict(self.P, wide, "filled")["tradeable_source"], "fill")
        self.assertTrue(spreads.verdict(self.P, wide, "filled")["tradeable"])
        self.assertIs(spreads.verdict(self.P, None, "unfilled", "spread_liquidity")["tradeable"], False)

    def test_a_pass_or_a_gateway_fault_is_judged_by_the_look(self):
        tight = self.look({"AAA": [100, 100.2], "HHH": [50, 50.05]})
        wide = self.look({"AAA": [99, 101], "HHH": [50, 50.05]})
        r = spreads.verdict(self.P, self.doc(tight))
        self.assertEqual((r["tradeable"], r["tradeable_source"], r["spread_at_pass"]), (True, "measured", 0.002))
        self.assertTrue(spreads.verdict(self.P, self.doc(wide, tight), "unfilled", "gateway_fault")["tradeable"])  # in by 8:35
        self.assertIs(spreads.verdict(self.P, self.doc(wide, wide))["tradeable"], False)
        self.assertIsNone(spreads.verdict(self.P, self.doc(wide))["tradeable"])   # night: the morning look never came
        self.assertIs(spreads.verdict({**self.P, "pass": "morning"}, {"passes": {"morning": {"at_pass": wide}}})["tradeable"], False)

    def test_no_quote_means_no_market_only_when_the_gateway_was_working(self):
        half = {"AAA": [100, 100.2]}
        self.assertIs(spreads.verdict(self.P, self.doc(self.look(half), self.look(half)))["tradeable"], False)
        self.assertIsNone(spreads.verdict(self.P, self.doc(self.look(half, ok=False), self.look(half, ok=False)))["tradeable"])
        self.assertIsNone(spreads.verdict(self.P, self.doc(self.look({}, why="no SPY")))["tradeable"])
        self.assertEqual(spreads.verdict(self.P, None)["tradeable_source"], "unknown")

    def test_the_judge_cannot_read_it(self):
        self.assertIn("Read(**/paper/spreads/**)", passes.DISALLOWED)
        self.assertIn("Read(**/screens/hits/**)", passes.DISALLOWED)     # nor the hits its list left out
        self.assertIn("Read(**/market_caps.json)", passes.DISALLOWED)    # nor the market values


class ScoredOnlyIfTradeable(unittest.TestCase):
    """learn.py from v5: a verdict the market wouldn't have let the book enter leaves the tests, takes and passes alike."""

    @staticmethod
    def row(i, session, verdict, bps, tradeable, fill=None):
        return {"id": f"{session}-P{i:02d}", "session": session, "verdict": verdict, "plan_bps": bps, "default_plan_bps": bps,
                "plan_mature": True, "default_plan_mature": True, "setup": "breakout", "direction": "long", "spy_bps": 0.0,
                "fill_status": fill, "paper_bps": None, "tradeable": tradeable, "recorded_at": f"{session}T21:00:00-05:00"}

    def rows(self):
        from factor_rotation.paper import learn
        v5, old = learn.TRADEABLE_FROM, "2026-11-20"
        return [self.row(1, v5, "take", 900.0, False, "unfilled"), self.row(2, v5, "take", 100.0, True, "filled"),
                self.row(3, v5, "take", 50.0, None, "unfilled"), self.row(4, v5, "pass", -800.0, False),
                self.row(5, v5, "pass", 0.0, None), self.row(6, v5, "pass", 20.0, True),
                self.row(7, old, "take", 700.0, False, "unfilled"), self.row(8, old, "pass", 10.0, None)]

    def test_from_v5_untradeable_verdicts_leave_both_sides_and_unknowns_stay(self):
        from factor_rotation.paper import learn
        kept = {r["id"][-3:] for r in learn.scored(self.rows())}
        self.assertEqual(kept, {"P02", "P03", "P05", "P06", "P07", "P08"})   # pre-v5 P07 stays: only takes were checked then
        counts = learn.tradeable_counts(self.rows())
        self.assertEqual((counts["dropped"], counts["unknown"]), ({"takes": 1, "passes": 1}, {"takes": 1, "passes": 1}))

    def test_the_main_test_leaves_them_out_but_execution_still_counts_every_take(self):
        from factor_rotation.paper import learn
        mt = learn.main_test(self.rows(), cost_bps=0.0)
        self.assertEqual((mt["n_takes"], mt["n_passes"]), (3, 3))
        self.assertEqual(mt["execution"]["unfilled_takes"], 3)
        self.assertEqual(mt["tradeable"]["dropped"], {"takes": 1, "passes": 1})
        self.assertTrue(any("Not tradeable" in line for line in learn._main_test_lines(mt)))


class ARepeatCountsOnce(unittest.TestCase):
    """learn.py from v6: a name judged again with nothing new is marked `repeat_of`, and the tests count the first verdict."""

    SIX_K = "https://www.sec.gov/Archives/edgar/data/1234567/000123456726000011/MainDocument.htm"

    def verdict(self, i, session, kind, decision, price, at, links=None, name="AAA", setup="edgar_6k", version=None):
        p = {"id": f"{session}-P{i:02d}", "session": session, "pass": kind, "name": name, "kind": "stock", "setup": setup,
             "direction": "long", "decision": decision, "reviewed": True, "recorded_at": at,
             "signal": {"numbers": {"price": price, "atr_pct": 0.05}, "primary_links": links or [self.SIX_K]}}
        return {**p, "version": version} if version else p

    def test_the_same_filing_at_about_the_same_price_is_a_repeat_whichever_way_it_went(self):
        from factor_rotation.paper import learn
        props = [self.verdict(11, "2026-11-30", "morning", "pass", 50.0, "2026-11-30T09:50:00-05:00"),
                 self.verdict(12, "2026-11-30", "midday", "take", 49.7, "2026-11-30T13:05:00-05:00"),
                 self.verdict(5, "2026-12-01", "night", "pass", 49.5, "2026-11-30T20:45:00-05:00")]
        self.assertEqual(learn.repeats(props), {"2026-11-30-P12": "2026-11-30-P11", "2026-12-01-P05": "2026-11-30-P12"})

    def test_a_new_filing_a_big_move_or_an_expired_window_is_a_new_question(self):
        from factor_rotation.paper import learn
        second = self.SIX_K.replace("000011", "000012")
        first = self.verdict(11, "2026-11-30", "morning", "pass", 50.0, "2026-11-30T09:50:00-05:00")
        self.assertEqual(learn.repeats([first, self.verdict(12, "2026-11-30", "midday", "take", 49.7, "2026-11-30T13:05:00-05:00",
                                                            links=[self.SIX_K, second])]), {})
        self.assertEqual(learn.repeats([first, self.verdict(12, "2026-11-30", "midday", "take", 55.0, "2026-11-30T13:05:00-05:00")]), {})
        # 12-03 looks back three sessions, to 12-01: a verdict for 11-30 is outside it.
        self.assertEqual(learn.repeats([first, self.verdict(9, "2026-12-03", "morning", "take", 49.7, "2026-12-03T09:50:00-05:00")]), {})
        self.assertEqual(learn.repeats([first, self.verdict(9, "2026-11-30", "midday", "take", 49.7, "2026-11-30T13:05:00-05:00",
                                                            name="BBB")]), {})

    def test_from_v6_the_repeat_leaves_the_tests_and_its_trade_stays_in_the_book(self):
        from factor_rotation.paper import learn
        row = ScoredOnlyIfTradeable.row
        rows = [{**row(11, "2026-11-30", "pass", -50.0, True), "version": "v6"},
                {**row(12, "2026-11-30", "take", 400.0, True, "filled"), "version": "v6", "repeat_of": "2026-11-30-P11"},
                {**row(13, "2026-11-30", "take", 100.0, True, "filled"), "version": "v6"},
                {**row(2, "2026-11-30", "take", 70.0, True, "filled"), "version": "v5", "repeat_of": "2026-11-25-P03"},
                {**row(7, "2026-11-20", "pass", 10.0, None), "version": "pre-v5", "repeat_of": "2026-11-19-P02"}]
        self.assertEqual({r["id"][-3:] for r in learn.scored(rows)}, {"P11", "P13", "P02", "P07"})   # only the v6 repeat leaves
        mt = learn.main_test(rows, cost_bps=0.0)
        self.assertEqual((mt["n_takes"], mt["n_passes"]), (2, 2))
        self.assertEqual(mt["repeats"], {"from": "v6", "takes": 1, "passes": 0})
        self.assertEqual(mt["execution"]["filled_takes"], 3)                                         # the real book keeps it
        self.assertTrue(any("Repeats" in line for line in learn._main_test_lines(mt)))
        self.assertEqual(dataset.ROLE["repeat_of"], "key")


class StampAndTable(Pass):
    def test_the_spreads_are_taken_after_each_pass_and_again_at_835_for_a_night_pass(self):
        from factor_rotation.paper import book, entries
        from test_three_pass import MORNING
        self.screen("night", "AAA", "BBB")
        self.record("night", SUNDAY_NIGHT, verdict("AAA", 1), verdict("BBB", 2, "pass", 2))
        book._write(entries.path(DAY), {**entries._blank(DAY), "handled": ["night"]})
        asked = []

        async def quotes(symbols, overnight):
            asked.append((tuple(symbols), overnight))
            return {s: (99.95, 100.05) for s in symbols if s != "BBB"}, {"BBB": "no overnight market"}
        import asyncio
        self.assertEqual(asyncio.run(spreads.keep(SUNDAY_NIGHT, quotes)), [("night", "at_pass")])
        self.assertEqual(asyncio.run(spreads.keep(SUNDAY_NIGHT, quotes)), [])          # once per moment
        self.assertTrue(asked[0][1] and "SPY" in asked[0][0])                            # overnight, with SPY beside
        doc = spreads.load(DAY)
        self.assertEqual(doc["passes"]["night"]["at_pass"]["missing"], {"BBB": "no overnight market"})
        self.assertEqual(asyncio.run(spreads.keep(MORNING, quotes)), [("night", "next_open")])
        self.assertFalse(asked[-1][1])
        rows = {r["name"]: r for r in dataset.rows()}
        self.assertEqual(rows["BBB"]["tradeable_source"], "measured")
        self.assertIs(rows["BBB"]["tradeable"], False)

    def test_a_look_the_gateway_failed_is_tried_again_three_times_at_most(self):
        from factor_rotation.paper import book, entries
        self.screen("night", "AAA")
        self.record("night", SUNDAY_NIGHT, verdict("AAA", 1))
        book._write(entries.path(DAY), {**entries._blank(DAY), "handled": ["night"]})

        async def dead(symbols, overnight):
            return {}, {s: "the gateway couldn't be asked" for s in symbols}
        import asyncio
        for _ in range(5):
            asyncio.run(spreads.keep(SUNDAY_NIGHT, dead))
        rec = spreads.load(DAY)["passes"]["night"]["at_pass"]
        self.assertEqual((rec["tries"], bool(rec["why"])), (3, True))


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

    def test_every_hit_is_scored_from_the_screens_prices_and_a_repeat_is_counted(self):
        """paper/hits.py: a hit the list left out is replayed on its default trade from the screen's live prices,
        and a name that hits two passes running says so."""
        import pandas as pd

        from factor_rotation.paper import hits

        def hit(name, status, **more):
            return {"name": name, "kind": "stock", "setup": "turn", "direction": "long", "status": status, "rank": 1,
                    "score": 3.0, "tier": "large_mid", "market_cap": 5e9, "numbers": {"rsi": 40.0},
                    "long": [name], "short": ["SPY"], "plan": {"horizon_days": 2, "stop": {"spread_pct": -3.0}}, **more}

        days = pd.to_datetime(["2026-11-16", "2026-11-17", "2026-11-18"])
        px = pd.concat([pd.DataFrame({"symbol": s, "date": days, "open": c, "close": c})
                        for s, c in {"AAA": [100, 102, 104], "BBB": [50, 50, 50], "SPY": [400, 400, 404]}.items()])
        first = {"session": "2026-11-17", "slot": "night", "built_at": "2026-11-16T20:30:00-05:00", "listed": 1,
                 "prices": {"AAA": 100.0, "SPY": 400.0}, "hits": [hit("AAA", "list_full"), hit("BBB", "listed")]}
        second = {**first, "slot": "morning", "built_at": "2026-11-17T09:45:00-05:00", "hits": [hit("AAA", "list_full")]}
        table = hits.rows(docs=[first, second], px=px)
        self.assertEqual([(r["name"], r["pass"], r["run"], r["listed"]) for r in table],
                         [("AAA", "night", 1, False), ("BBB", "night", 1, True), ("AAA", "morning", 2, False)])
        a, b = table[0], table[1]
        self.assertEqual((a["plan_status"], a["plan_bps"], a["spy_bps"], a["plan_exit"]), ("time", 300.0, 100.0, "2026-11-18"))
        self.assertEqual((a["market_cap"], a["rsi"], a["long_legs"], a["short_legs"]), (5e9, 40.0, "AAA", "SPY"))
        self.assertEqual(b["plan_status"], "unpriced")                 # BBB had no live price on the screen: not guessed
        # nobody set a hold for a hit the list left out, so it is scored at every hold: two sessions have settled
        self.assertEqual([a[f"held_{n}"] for n in (1, 2, 3)], [200.0, 300.0, None])
        self.assertEqual([a[f"stopped_{n}"] for n in (1, 2)], [200.0, 300.0])
        self.assertIsNone(b["held_1"])
        self.assertEqual(list(table[0]), hits.NAMES)
        self.assertTrue(all(role in dataset.ROLES for _, role, _ in hits.COLUMNS))

    def test_the_table_folder_gets_the_hits_table_too(self):
        self.screen("night", "AAA")
        self.record("night", SUNDAY_NIGHT, verdict("AAA", 1))
        r = dataset.build()
        self.assertEqual(r["hits"], 0)                                 # no saved hits in this journal: an empty table
        with open(dataset.folder() / "hits.csv") as f:
            self.assertEqual(next(csv.reader(f)), hits_names())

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
