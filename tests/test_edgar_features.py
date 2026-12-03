"""Tests for upgraded SEC EDGAR parsing/backfill/event-study and point-in-time 5m microstructure features."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from factor_rotation import edgar, screen
from factor_rotation.config import NY
from factor_rotation.paper import features


FORM4_10B5_1_XML = b"""<?xml version="1.0"?>
<ownershipDocument>
  <aff10b5One>1</aff10b5One>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Cannon-Brookes Michael</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>1</isDirector><isOfficer>1</isOfficer><isTenPercentOwner>1</isTenPercentOwner>
      <officerTitle>Co-Chief Executive Officer</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-30</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>13400</value></transactionShares>
        <transactionPricePerShare><value>145.00</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts>
        <sharesOwnedFollowingTransaction><value>400000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <footnotes>
    <footnote id="F1">The transactions reported were effected pursuant to a Rule 10b5-1 trading plan adopted on August 9, 2026.</footnote>
  </footnotes>
</ownershipDocument>
"""

FORM4_DISC_BIG_STAKE_XML = b"""<?xml version="1.0"?>
<ownershipDocument>
  <aff10b5One>0</aff10b5One>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Alice Smith</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>0</isDirector><isOfficer>1</isOfficer><isTenPercentOwner>0</isTenPercentOwner>
      <officerTitle>Chief Executive Officer</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-24</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>5000</value></transactionShares>
        <transactionPricePerShare><value>40.00</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts>
        <sharesOwnedFollowingTransaction><value>25000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
"""


class EdgarUpgradeTests(unittest.TestCase):
    def test_parse_form4_detects_10b5_1_and_stake_increase(self):
        p1 = edgar.parse_form4(FORM4_10B5_1_XML)
        self.assertTrue(p1["rule_10b5_1"])
        self.assertEqual(p1["plan_adopted"], "August 9, 2026")
        self.assertTrue(p1["c_suite"])
        self.assertEqual(len(p1["buys"]), 1)
        self.assertTrue(p1["buys"][0]["rule_10b5_1"])
        self.assertAlmostEqual(p1["buys"][0]["stake_increase_pct"], 13400 / (400000 - 13400), places=3)

        p2 = edgar.parse_form4(FORM4_DISC_BIG_STAKE_XML)
        self.assertFalse(p2["rule_10b5_1"])
        self.assertTrue(p2["c_suite"])
        self.assertAlmostEqual(p2["buys"][0]["stake_increase_pct"], 0.25, places=3)
        self.assertFalse(p2["buys"][0]["new_position"])

    def test_fetch_recent_skips_10b5_1_and_classifies_new_8k_tags(self):
        tickers = {"0": {"ticker": "TEAM", "cik_str": 1001}, "1": {"ticker": "GOOD", "cik_str": 1002},
                   "2": {"ticker": "CYBR", "cik_str": 1003}, "3": {"ticker": "CTRL", "cik_str": 1004}}
        efts_8k = {"hits": {"total": {"value": 3}, "hits": [
            {"_id": "a1:c.htm", "_source": {"sequence": 1, "ciks": ["0000001003"], "form": "8-K", "items": ["1.05"], "file_date": "2026-11-24", "adsh": "a1"}},
            {"_id": "a2:d.htm", "_source": {"sequence": 1, "ciks": ["0000001004"], "form": "8-K", "items": ["5.01"], "file_date": "2026-11-24", "adsh": "a2"}},
            {"_id": "a3:e.htm", "_source": {"sequence": 1, "ciks": ["0000001002"], "form": "8-K", "items": ["1.01"], "file_date": "2026-11-24", "adsh": "a3"}},
        ]}}
        efts_f4 = {"hits": {"total": {"value": 2}, "hits": [
            {"_id": "f1:plan.xml", "_source": {"sequence": 1, "ciks": ["0000001001"], "form": "4", "items": [], "file_date": "2026-11-24", "adsh": "f1"}},
            {"_id": "f2:disc.xml", "_source": {"sequence": 1, "ciks": ["0000001002"], "form": "4", "items": [], "file_date": "2026-11-24", "adsh": "f2"}},
        ]}}
        empty = {"hits": {"total": {"value": 0}, "hits": []}}

        def fake_fetch(url: str) -> bytes:
            if "company_tickers.json" in url:
                return json.dumps(tickers).encode()
            if "forms=8-K" in url:
                return json.dumps(efts_8k).encode()
            if "forms=4" in url:
                return json.dumps(efts_f4).encode()
            if url.endswith("/plan.xml"):
                return FORM4_10B5_1_XML
            if url.endswith("/disc.xml"):
                return FORM4_DISC_BIG_STAKE_XML
            return json.dumps(empty).encode()

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(edgar, "_cache_dir", return_value=Path(tmp)):
                res = edgar.fetch_recent(["TEAM", "GOOD", "CYBR", "CTRL"], date(2026, 11, 24), fetcher=fake_fetch)
        self.assertTrue(res["ok"])
        self.assertNotIn("TEAM", res["by_symbol"])  # 10b5-1 autopilot buy filtered out!
        self.assertEqual(res["counts"]["form4_10b5_1_skipped"], 1)
        self.assertEqual(res["counts"]["form4_buys"], 1)
        good_buy = next(e for e in res["by_symbol"]["GOOD"] if e["setup"] == "edgar_insider_buy")
        self.assertIn("+25.0% stake", good_buy["why"])
        self.assertIn("discretionary", good_buy["why"])
        self.assertEqual(res["by_symbol"]["CYBR"][0]["direction"], "short")  # 1.05 cyber breach
        self.assertEqual(res["by_symbol"]["CTRL"][0]["direction"], "long")   # 5.01 change in control
        self.assertTrue(any(e["setup"] == "edgar_8k_catalyst" for e in res["by_symbol"]["GOOD"]))

    def test_backfill_and_study_zero_lookahead(self):
        dates = pd.bdate_range("2026-10-01", periods=35)
        spy_c = np.full(len(dates), 500.0)
        aaa_c = np.full(len(dates), 100.0)
        # Filing on dates[20]; stock rises +6% over next 5 sessions
        aaa_c[21:] = 106.0
        px = pd.concat([
            pd.DataFrame({"date": dates, "symbol": "SPY", "open": spy_c, "high": spy_c * 1.005, "low": spy_c * 0.995, "close": spy_c, "volume": 1e7}),
            pd.DataFrame({"date": dates, "symbol": "AAA", "open": aaa_c, "high": aaa_c * 1.01, "low": aaa_c * 0.99, "close": aaa_c, "volume": 1e6}),
        ], ignore_index=True)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bf = root / "bf.json"
            bf.write_text(json.dumps({
                "start": "2026-10-01", "end": "2026-11-15",
                "events": [{"symbol": "AAA", "setup": "edgar_insider_buy", "direction": "long",
                            "filed": dates[20].strftime("%Y-%m-%d"), "adsh": "x1", "items": ["F4_DISC_BUY"],
                            "value": 250000, "insiders": 1, "c_suite": True, "stake_increase_pct": 0.25, "new_position": False}],
            }))
            res = edgar.study(bf, bars_df=px, out_dir=root)
            self.assertEqual(res["events_scored"], 1)
            b0 = next(b for b in res["buckets"] if "discretionary buy (ALL)" in b["bucket"])
            self.assertAlmostEqual(b0["d5_bp"], 600.0, places=0)
            self.assertTrue((root / "STUDY.md").exists())


class MicrostructureFeaturesTests(unittest.TestCase):
    def test_intraday_features_strictly_point_in_time_and_detects_institutional_accumulation(self):
        # Build 78 five-minute bars for 2026-11-24 (09:30 -> 15:55 ET) steadily climbing from 100 -> 110,
        # plus a future crash on 2026-11-25 that MUST NOT leak when as_of_dt is 2026-11-24 16:05 ET!
        idx1 = pd.date_range("2026-11-24 09:30", periods=78, freq="5min", tz=NY)
        c1 = np.linspace(100.0, 110.0, 78)
        v1 = np.full(78, 10_000.0)
        v1[-12:] = 30_000.0  # heavy final-hour volume
        idx2 = pd.date_range("2026-11-25 09:30", periods=20, freq="5min", tz=NY)
        c2 = np.full(20, 50.0)  # future crash
        v2 = np.full(20, 10_000.0)
        df = pd.DataFrame(
            {"open": np.concatenate([c1, c2]), "high": np.concatenate([c1, c2]),
             "low": np.concatenate([c1, c2]), "close": np.concatenate([c1, c2]),
             "volume": np.concatenate([v1, v2])},
            index=idx1.append(idx2),
        )
        as_of = datetime(2026, 11, 24, 16, 5, tzinfo=NY)
        f = features.extract_intraday_features(df, as_of)
        self.assertEqual(f["ix_session"], "2026-11-24")
        self.assertEqual(f["ix_bars"], 78)
        self.assertGreater(f["twap_drift"], 0.04)
        self.assertGreater(f["vwap_drift"], 0.03)
        self.assertAlmostEqual(f["intraday_close_pos"], 1.0, places=3)
        self.assertGreater(f["afternoon_drift"], 0.04)
        self.assertGreater(f["last_hour_vol_share"], 0.30)  # heavy final-hour volume


if __name__ == "__main__":
    unittest.main()
