"""Dedicated small-cap operating-company universe (`smallcap_stocks.json`, built by `fr smallcap`).

Designed for the `smallcap` profile (`FR_PROFILE=smallcap`):
  - Market value: $250M to $2.5B to enter ($175M to $3.25B hysteresis to stay)
  - Liquidity:    median 60-session daily dollar volume >= $5M ($3.5M to stay)
  - Price/history: close >= $5 and >= 200 trading sessions of history
  - Hygiene:      US-listed operating common stocks only — strips closed-end funds, BDCs,
                  REITs, SPACs/blank checks, royalty/realty trusts, warrants, units, preferreds
  - Tags:         flags `biotech: true` on Biotechnology / Major Pharmaceuticals so scoring can
                  cleanly separate binary clinical names from core operating small caps.

Unlike `smallmid.py` (which only holds names not already in S&P 500/400/foreign), `smallcap_stocks.json`
is self-contained: it includes every qualifying US-listed operating small cap in the $250M-$2.5B band.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from . import bars, smallmid, storage
from .universe import BARS_ONLY, ETFS

PATH = Path(__file__).with_name("smallcap_stocks.json")

CAP = (250e6, 2.5e9)          # market value to enter
KEEP_CAP = (175e6, 3.25e9)    # market value hysteresis to stay
FLOOR = 5e6                   # median 60-session daily dollar volume to enter
KEEP_FLOOR = 3.5e6            # liquidity hysteresis to stay
WINDOW = 60
MIN_PRICE = 5.0
MIN_SESSIONS = 200
MIN_LISTING = 3000
MAX_SHRINK = 0.6

# Strict operating-company hygiene (eliminates CEFs, BDCs, REITs, SPACs, royalty/realty trusts, non-common shares).
NOT_OPERATING_INDUSTRIES = {
    "Real Estate Investment Trusts",
    "Blank Checks",
    "Trusts Except Educational Religious and Charitable",
    "Investment Managers",
}
NOT_COMMON = re.compile(
    r"\b(Warrants?|Units?|Rights?|Preferred|Notes|Debentures|Fund|Trust|Acquisition|Depositary|"
    r"BDC|Closed-End|Municipal|Income|Capital\s+Corp\.?|Investment\s+Corp\.?|Lending|Royalty|Realty|ETF|ETN)\b",
    re.I,
)
BIOTECH_RE = re.compile(
    r"^(Biotechnology:\s*(Pharmaceutical|Biological|Commercial)|Biotechnology$|Major Pharmaceuticals$|Pharmaceutical Preparations$)",
    re.I,
)


def is_biotech(industry: str) -> bool:
    """True for clinical biotech / pharma industries with binary trial or FDA gap risk."""
    return bool(BIOTECH_RE.search((industry or "").strip()))


def _meridian_non_operating() -> set[str]:
    """Optional Sharadar security_master hygiene set: strips REITs, Shell Companies/SPACs, CEFs, and delisted names."""
    from . import meridian

    df = meridian._read_cached("security_master.parquet")
    if df.empty or "ticker" not in df.columns:
        return set()
    ind = df["industry"].fillna("").astype(str)
    cat = df["category"].fillna("").astype(str)
    bad = (
        (df["isdelisted"].fillna("") == "Y")
        | ind.str.startswith("REIT -")
        | ind.isin({"Shell Companies", "Closed-End Fund - Debt", "Closed-End Fund - Equity", "Closed-End Fund - Foreign"})
        | cat.str.contains("ETF|CEF|Preferred", case=False, regex=True)
    )
    return set(df.loc[bad, "ticker"].astype(str).tolist())


def operating(row: dict[str, Any], *, non_operating_syms: set[str] | None = None) -> bool:
    """True if `row` from Nasdaq's screener is a clean operating common stock."""
    sym = (row.get("symbol") or "").strip()
    if not sym or not sym.isalpha():
        return False
    if sym in ETFS or sym in BARS_ONLY:
        return False
    if non_operating_syms and sym in non_operating_syms:
        return False
    if (row.get("industry") or "") in NOT_OPERATING_INDUSTRIES:
        return False
    if NOT_COMMON.search(row.get("name") or ""):
        return False
    return True


def current() -> dict[str, dict[str, Any]]:
    """Current `smallcap_stocks.json` stocks dict, or {} if not yet built."""
    if not PATH.exists():
        return {}
    return json.loads(PATH.read_text()).get("stocks") or {}


def stocks() -> dict[str, dict[str, Any]]:
    return current()


def symbols() -> list[str]:
    return sorted(current().keys())


def screen_universe() -> list[str]:
    """Every small-cap operating stock plus the ETF hedge/benchmark set (always includes IWM & SPY)."""
    return sorted({*symbols(), *ETFS})


def market_caps() -> dict[str, float]:
    """Symbol -> latest recorded market cap from `smallcap_stocks.json`."""
    return {s: float(info["market_cap"]) for s, info in current().items() if info.get("market_cap")}


def _local_volumes(syms: list[str]) -> dict[str, dict[str, Any]]:
    """Compute volume/price/session metrics from already-downloaded daily bars where fresh."""
    out: dict[str, dict[str, Any]] = {}
    for s in syms:
        df = bars._read(bars.bars_path(s))
        if df is None or df.empty or len(df) < MIN_SESSIONS:
            continue
        c = df["close"].astype(float)
        v = df["volume"].astype(float)
        dollars = (c * v).dropna()
        if dollars.empty:
            continue
        out[s] = {
            "price": float(c.iloc[-1]),
            "sessions": int(len(df)),
            "usd_volume_20d": float(dollars.tail(20).median()),
            "usd_volume_60d": float(dollars.tail(WINDOW).median()),
        }
    return out


def volumes(syms: list[str]) -> dict[str, dict[str, Any]]:
    """Use local daily bars first, then fetch missing symbols in bulk from Yahoo."""
    out = _local_volumes(syms)
    missing = [s for s in syms if s not in out]
    if missing:
        out.update(smallmid.volumes(missing))
    return out


def build(
    today: date | None = None,
    rows: list[dict[str, Any]] | None = None,
    vols=None,
    now: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build (new_doc, change_summary) for `smallcap_stocks.json`."""
    today = today or date.today()
    rows = smallmid.listing() if rows is None else rows
    if len(rows) < MIN_LISTING and vols is None:
        raise ValueError(f"the listing came back with {len(rows)} rows; not rebuilding from that")
    now = current() if now is None else now
    non_op = _meridian_non_operating() if vols is None else set()
    pool: dict[str, dict[str, Any]] = {}
    for r in rows:
        s = r["symbol"]
        lo, hi = KEEP_CAP if s in now else CAP
        if operating(r, non_operating_syms=non_op) and lo <= r["cap"] <= hi:
            pool[s] = r
    seen = (vols or volumes)(sorted(pool))
    built: dict[str, dict[str, Any]] = {}
    left: dict[str, str] = {}
    for s, r in sorted(pool.items()):
        v = seen.get(s)
        floor = KEEP_FLOOR if s in now else FLOOR
        if not v:
            why = "no bars from Yahoo"
        elif v["sessions"] < MIN_SESSIONS:
            why = f"{v['sessions']} sessions of history"
        elif v["price"] < MIN_PRICE:
            why = f"price ${v['price']:.2f}"
        elif v["usd_volume_60d"] < floor:
            why = f"${v['usd_volume_60d'] / 1e6:.1f}M a day"
        else:
            ind = r.get("industry") or ""
            built[s] = {
                "index": "smallcap",
                "name": r["name"],
                "sector": r.get("sector") or "",
                "industry": ind,
                "country": r.get("country") or "",
                "biotech": is_biotech(ind),
                "market_cap": round(r["cap"]),
                "price": round(v["price"], 2),
                "usd_volume_20d": round(v["usd_volume_20d"]),
                "usd_volume_60d": round(v["usd_volume_60d"]),
                "added": (now.get(s) or {}).get("added") or today.isoformat(),
            }
            continue
        if s in now:
            left[s] = why
    for s in now:
        if s not in built and s not in left:
            left[s] = "no longer listed in the band"
    if now and len(built) < MAX_SHRINK * len(now):
        raise ValueError(f"the rebuild keeps {len(built)} of {len(now)} names; not writing that")
    biotech_n = sum(1 for info in built.values() if info.get("biotech"))
    doc = {
        "note": (
            "Dedicated small-cap operating-company universe for `FR_PROFILE=smallcap`: US-listed operating "
            "common stocks worth $250M to $2.5B with median 60-session daily dollar volume >= $5M, close >= $5, "
            "and >= 200 sessions of history (stays while $175M-$3.25B and >= $3.5M/day). Strips closed-end funds, "
            "BDCs, REITs, SPACs, trusts, warrants, units, and preferreds. Rebuilt by `fr smallcap --write`."
        ),
        "updated": today.isoformat(),
        "rules": {
            "cap": list(CAP),
            "keep_cap": list(KEEP_CAP),
            "floor_usd": FLOOR,
            "keep_floor_usd": KEEP_FLOOR,
            "window_sessions": WINDOW,
            "min_price": MIN_PRICE,
            "min_sessions": MIN_SESSIONS,
        },
        "stocks": built,
    }
    return doc, {
        "names": len(built),
        "biotech": biotech_n,
        "added": sorted(set(built) - set(now)),
        "left": left,
        "pool": len(pool),
    }


def write(doc: dict[str, Any]) -> Path:
    return storage.atomic_write_text(PATH, json.dumps(doc, indent=1) + "\n")
