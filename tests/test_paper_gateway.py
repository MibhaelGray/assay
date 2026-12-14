"""The paper gateway's quotes: what counts as a bid and ask, and the reason kept for a name that has none.
No network, no gateway.

    uv run python -m unittest discover -s tests
"""

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

from factor_rotation import profiles, screen, serve, watch
from factor_rotation.config import NY
from factor_rotation.paper import broker, entries, gateway, proposals, spreads

nan = float("nan")


class QuoteReasons(unittest.TestCase):
    def test_a_missing_quote_comes_with_the_gateways_reason(self):
        self.assertEqual(gateway._book(N(bid=99.9, ask=100.1)), (99.9, 100.1))
        self.assertEqual(gateway._book(N(bid=100.0, ask=100.0)), (100.0, 100.0))    # a locked book is still a quote
        for bid, ask in ((nan, nan), (-1.0, 100.1), (99.9, -1.0), (100.2, 100.1), (None, None)):
            self.assertIsNone(gateway._book(N(bid=bid, ask=ask)))
        why = gateway._why_no_book
        self.assertIn("live IBKR login is in use somewhere else", why(N(bid=nan, ask=nan), (10197, "No market data during competing live session")))
        self.assertIn("(IBKR error 10197)", why(N(bid=nan, ask=nan), (10197, "x")))
        self.assertIn("no market data subscription", why(N(bid=nan, ask=nan), (10168, "x")))
        self.assertEqual(why(N(bid=nan, ask=nan), (999, "Something new")), "Something new (IBKR error 999)")
        self.assertEqual(why(N(bid=99.9, ask=-1.0), None), "the gateway sent a bid and no ask")
        self.assertIn("no bid or ask within 8 seconds and gave no reason", why(N(bid=nan, ask=nan), None))

    def test_quotes_are_asked_for_again_unless_the_gateway_refused(self):
        asked = []

        class IB:
            def reqMktData(self, c, *a):
                asked.append(c.symbol)
                n = asked.count(c.symbol)
                if c.symbol == "LATE":                                     # its book shows up on the second ask
                    return N(contract=c, bid=10.0 if n > 1 else nan, ask=10.1 if n > 1 else nan, last=nan)
                if c.symbol == "REFUSED":
                    m.errors[c.conId] = (10197, "No market data during competing live session")
                return N(contract=c, bid=nan, ask=nan, last=nan)

            def cancelMktData(self, c):
                pass

        m = gateway.IBMarket.__new__(gateway.IBMarket)
        m.ib, m.errors = IB(), {}

        async def contracts(symbols, overnight):
            return {s: N(symbol=s, conId=i + 1) for i, s in enumerate(symbols)}
        m._contracts = contracts
        with mock.patch.object(gateway.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(m.quotes(["LATE", "REFUSED", "EMPTY"], False, tries=3, need_books=True))
        self.assertEqual(m.books, {"LATE": (10.0, 10.1)})
        self.assertEqual((asked.count("LATE"), asked.count("REFUSED"), asked.count("EMPTY")), (2, 1, 3))
        self.assertIn("live IBKR login", m.missing["REFUSED"])
        self.assertIn("gave no reason", m.missing["EMPTY"])

    def test_a_gateway_that_cannot_be_reached_gives_its_reason_for_every_name(self):
        class Down:
            async def __aenter__(self):
                raise ConnectionRefusedError("nothing is listening on 4002")

            async def __aexit__(self, *exc):
                pass
        with mock.patch.object(gateway, "IBMarket", Down), self.assertLogs(gateway.log, "WARNING"):
            books, missing = asyncio.run(gateway.gateway_books(["AAA", "HHH"], False))
        self.assertEqual(books, {})
        self.assertIn("ConnectionRefusedError: nothing is listening on 4002", missing["AAA"])
        self.assertEqual(set(missing), {"AAA", "HHH"})

    def test_contracts_aborts_early_after_consecutive_timeouts(self):
        calls = 0

        class SlowIB:
            async def qualifyContractsAsync(self, *contracts):
                nonlocal calls
                calls += 1
                await asyncio.sleep(5)
                return []

        m = gateway.IBMarket.__new__(gateway.IBMarket)
        m.ib = SlowIB()
        syms = [f"S{i}" for i in range(gateway.SNAPSHOT_BATCH * 4)]
        with mock.patch.object(gateway, "QUALIFY_TIMEOUT", 0.01):
            with self.assertRaises(TimeoutError):
                asyncio.run(m._contracts(syms, overnight=True, max_timeouts=2))
        self.assertEqual(calls, 2)


class Preflight(unittest.TestCase):
    def test_healthy_gateway_is_silent_and_does_not_restart(self):
        sent, restarted = [], []
        res = gateway.preflight(
            "Morning pass",
            probe=lambda: ("ok", None),
            restarter=lambda why: (restarted.append(why) or True, "restarted"),
            sleeper=lambda _: None,
            sender=lambda t, b: sent.append((t, b)),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["restarted"])
        self.assertEqual(restarted, [])
        self.assertEqual(sent, [])

    def test_hung_gateway_restarts_silently_when_recovery_succeeds(self):
        probes = iter([("down", "gateway lost IBKR (2110)"), ("ok", None)])
        sent, restarted = [], []
        res = gateway.preflight(
            "Night pass",
            probe=lambda: next(probes),
            restarter=lambda why: (restarted.append(why) or True, "restarted"),
            sleeper=lambda _: None,
            sender=lambda t, b: sent.append((t, b)),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "recovered")
        self.assertTrue(res["restarted"])
        self.assertEqual(len(restarted), 1)
        self.assertEqual(sent, [])

    def test_persistent_10197_pings_telegram_to_close_phone_app(self):
        probes = iter([("10197", "competing live session"), ("10197", "competing live session")])
        sent = []
        res = gateway.preflight(
            "Midday pass",
            probe=lambda: next(probes),
            restarter=lambda why: (True, "restarted"),
            sleeper=lambda _: None,
            sender=lambda t, b: sent.append((t, b)),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "10197")
        self.assertEqual(len(sent), 1)
        self.assertIn("close IBKR on phone", sent[0][0])
        self.assertIn("10197", sent[0][1])

    def test_still_down_after_restart_alerts_telegram(self):
        probes = iter([("down", "timeout"), ("down", "still timeout")])
        sent = []
        res = gateway.preflight(
            "Paper close",
            probe=lambda: next(probes),
            restarter=lambda why: (True, "restarted"),
            sleeper=lambda _: None,
            sender=lambda t, b: sent.append((t, b)),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "down")
        self.assertEqual(len(sent), 1)
        self.assertIn("paper gateway down", sent[0][0])


class ShadowSpreadsClientId(unittest.TestCase):
    def test_gateway_client_ids_are_distinct(self):
        ids = {
            "broker": broker.PaperSettings().client_id,
            "serve": serve.PAPER_CLIENT_ID,
            "shadow_spreads": gateway.SHADOW_SPREADS_CLIENT_ID,
            "preflight": gateway.PREFLIGHT_CLIENT_ID,
            "data": gateway.DATA_CLIENT_ID,
            "watch_quote": watch.QUOTE_CLIENT,
            "watch_probe": watch.PROBE_CLIENT,
            "screen_overnight": screen.OVERNIGHT_CLIENT,
            "screen_sweep": screen.SWEEP_CLIENT,
        }
        self.assertEqual(len(set(ids.values())), len(ids), f"colliding IB Gateway client IDs: {ids}")

    def test_gateway_books_forwards_explicit_client_id(self):
        seen = []

        class FakeMarket:
            def __init__(self, client_id=None):
                seen.append(client_id)
                self.books = {"SPY": (500.0, 500.05)}
                self.missing = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def quotes(self, symbols, overnight, tries=1, need_books=False):
                return {"SPY": 500.02}

        with mock.patch.object(gateway, "IBMarket", FakeMarket):
            books, missing = asyncio.run(gateway.gateway_books(["SPY"], False, client_id=gateway.SHADOW_SPREADS_CLIENT_ID))
        self.assertEqual(seen, [gateway.SHADOW_SPREADS_CLIENT_ID])
        self.assertEqual(books, {"SPY": (500.0, 500.05)})
        self.assertEqual(missing, {})

    def test_spreads_keep_uses_shadow_client_id_for_smallcap_profile(self):
        calls = []

        async def fake_gateway_books(symbols, overnight, client_id=None):
            calls.append(client_id)
            return {s: (100.0, 100.05) for s in symbols}, {}

        now = datetime(2026, 12, 14, 10, 1, tzinfo=NY)
        prop_doc = {"proposals": [{"pass": "morning", "long": ["QCRH"], "short": ["KRE"], "signal": {"hedge": "KRE"}}]}
        entry_doc = {"handled": ["morning"]}

        for prof, expected_id in ((profiles.SMALLCAP, gateway.SHADOW_SPREADS_CLIENT_ID), (profiles.SWING, None)):
            calls.clear()
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with mock.patch.object(profiles, "active", return_value=prof), \
                        mock.patch.object(proposals, "root", return_value=root), \
                        mock.patch.object(proposals, "load", return_value=prop_doc), \
                        mock.patch.object(entries, "load", return_value=entry_doc), \
                        mock.patch.object(spreads, "gateway_books", side_effect=fake_gateway_books):
                    took = asyncio.run(spreads.keep(now=now))
            self.assertEqual(took, [("morning", "at_pass")])
            self.assertEqual(calls, [expected_id])


if __name__ == "__main__":
    unittest.main()
