"""Instrument universe: the ETFs we track, the factor pairs we trade, and the
largest constituents behind them.

Constituent lists are a seed. Refresh them from issuer holdings files
periodically; weights drift and index reconstitutions change the top names.

Two tiers (widened 2026-11-12):
- CONSTITUENTS: the 110 largest stocks. The daily brief and the market regime use every fund but only these
  stocks.
- ETFS adds more industry funds, and INDEX_STOCKS (index_stocks.json) adds the rest of the S&P 500 and
  S&P 400 that trades at least $20M a day, and (since 2026-11-18) the big US-listed foreign companies neither
  index holds (foreign_stocks.json). The swing screen, the nightly bars and earnings dates, and the
  hedge choices cover both tiers.
"""

import json
from dataclasses import dataclass
from pathlib import Path

BROAD = ["SPY", "QQQ", "IWM", "DIA", "RSP", "MDY"]

SECTORS = [
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY",
    "XLP", "XLU", "XLB", "XLRE", "XLC",
]

CORE_INDUSTRIES = ["SMH", "IGV", "KRE", "XBI", "ITB", "XOP", "XRT", "ARKK"]

# Added 2026-11-12, each trading at least $50M a day: more industry signals for the screen and closer hedges.
MORE_INDUSTRIES = [
    "SOXX",  # semiconductors (cap-weighted, beside SMH)
    "XSD",   # semiconductors, equal weight
    "CIBR",  # cybersecurity
    "IBB",   # biotech, large caps (XBI is equal weight)
    "IHI",   # medical devices
    "KBE",   # banks, equal weight
    "KIE",   # insurance
    "IYT",   # transports
    "JETS",  # airlines
    "XHB",   # home builders and building products
    "PAVE",  # US infrastructure
    "XAR",   # aerospace and defense
    "OIH",   # oil services
    "XME",   # metals and mining
    "COPX",  # copper miners
    "GDX",   # gold miners
    "URA",   # uranium
    "TAN",   # solar
]

INDUSTRIES = CORE_INDUSTRIES + MORE_INDUSTRIES

FACTORS = ["MTUM", "QUAL", "USMV", "VLUE", "IWF", "IWD", "SPHB", "SPLV", "IJR"]

CROSS_ASSET = ["TLT", "IEF", "HYG", "LQD", "GLD", "SLV", "USO", "UUP", "EFA", "EEM", "FXI", "IBIT"]

ETFS = BROAD + SECTORS + INDUSTRIES + FACTORS + CROSS_ASSET

CONSTITUENTS = [
    "NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "BRK B", "JPM",
    "LLY", "V", "ORCL", "MA", "NFLX", "XOM", "COST", "WMT", "PLTR", "HD",
    "JNJ", "ABBV", "BAC", "PG", "UNH", "AMD", "CRM", "KO", "CVX", "GE",
    "CSCO", "WFC", "IBM", "MU", "GS", "MS", "CAT", "PM", "LIN", "MRK",
    "INTU", "NOW", "ADBE", "QCOM", "TXN", "AMAT", "LRCX", "KLAC", "ANET", "PANW",
    "INTC", "ISRG", "AXP", "RTX", "UBER", "BKNG", "T", "VZ", "TMUS", "DIS",
    "PEP", "MCD", "LOW", "NKE", "SBUX", "TJX", "MDLZ", "MO", "CL", "PGR",
    "C", "SCHW", "BLK", "SPGI", "COF", "TMO", "ABT", "DHR", "AMGN", "GILD",
    "PFE", "BMY", "VRTX", "COP", "EOG", "SLB", "OXY", "MPC", "NEE", "SO",
    "DUK", "CEG", "VST", "HON", "UNP", "DE", "BA", "LMT", "ETN", "GEV",
    "PLD", "AMT", "EQIX", "WELL", "SHW", "APD", "FCX", "NEM", "COIN", "MSTR",
]


# The rest of the S&P 500 and S&P 400 above the $20M volume floor, with each name's index, GICS sector and
# sub-industry (index_stocks.json).
# Since 2026-11-18 also big foreign companies listed in the US that neither index holds, such as TSMC
# (foreign_stocks.json, "index": "foreign"), on the same $20M floor.
# Since 2026-11-28 (expanded 2026-12-05 to $600M-$10B / $15M/day) also the small/mid tier: operating companies worth
# $600M to $10B that trade $15M a day or more over 60 sessions (smallmid_stocks.json, "index": "smallmid", rebuilt
# by smallmid.py). A name the other two lists hold is theirs, so a small/mid name that joins an index changes tier.
_SMALLMID = Path(__file__).with_name("smallmid_stocks.json")
INDEX_STOCK_INFO: dict[str, dict] = {**(json.loads(_SMALLMID.read_text())["stocks"] if _SMALLMID.exists() else {}),
                                     **json.loads((Path(__file__).with_name("index_stocks.json")).read_text())["stocks"],
                                     **json.loads((Path(__file__).with_name("foreign_stocks.json")).read_text())["stocks"]}
FOREIGN_STOCKS = sorted(s for s, i in INDEX_STOCK_INFO.items() if i["index"] == "foreign")
SMALLMID_STOCKS = sorted(s for s, i in INDEX_STOCK_INFO.items() if i["index"] == "smallmid" and s not in CONSTITUENTS)
INDEX_STOCKS = sorted(s for s in INDEX_STOCK_INFO if s not in CONSTITUENTS)


def cap_tier(name: str, kind: str = "stock") -> str:
    """The universe tier a verdict's name belongs to, for scoring the tiers apart: smallcap (when running the
    dedicated small-cap profile), smallmid (the $600M to $10B tier), etf_basket (a fund, a basket or a factor pair)
    or large_mid (everything else: the S&P 500 and 400, the big foreign listings, and any name from outside the lists)."""
    from . import profiles
    if kind in ("etf", "basket", "factor") or name in ETFS:
        return "etf_basket"
    if profiles.is_smallcap():
        return "smallcap"
    return "smallmid" if name in SMALLMID_STOCKS else "large_mid"


@dataclass(frozen=True)
class FactorPair:
    name: str
    long: str
    short: str
    description: str


FACTOR_PAIRS = [
    FactorPair("momentum", "MTUM", "USMV", "momentum vs low volatility"),
    FactorPair("high_beta", "SPHB", "SPLV", "high beta vs low volatility"),
    FactorPair("growth_value", "IWF", "IWD", "large-cap growth vs value"),
    FactorPair("size", "IWM", "SPY", "small caps vs large caps"),
    FactorPair("small_quality", "IJR", "IWM", "quality-screened small caps vs Russell 2000"),
    FactorPair("breadth", "RSP", "SPY", "equal weight vs cap weight"),
    FactorPair("megacap_tech", "QQQ", "RSP", "Nasdaq-100 vs equal-weight S&P"),
    FactorPair("cyclical_defensive", "XLY", "XLP", "discretionary vs staples"),
    FactorPair("tech_utilities", "XLK", "XLU", "tech vs utilities"),
    FactorPair("semis_software", "SMH", "IGV", "semiconductors vs software"),
    FactorPair("banks", "KRE", "XLF", "regional banks vs broad financials"),
    FactorPair("energy", "XLE", "SPY", "energy vs market"),
    FactorPair("quality", "QUAL", "SPY", "quality vs market"),
    FactorPair("value", "VLUE", "SPY", "value vs market"),
    FactorPair("credit", "HYG", "IEF", "high yield vs treasuries"),
    # Added 2026-11-12 with the wider industry funds.
    FactorPair("transports", "IYT", "SPY", "transports vs market"),
    FactorPair("gold_miners", "GDX", "GLD", "gold miners vs gold"),
    FactorPair("biotech_size", "XBI", "IBB", "small biotech vs large biotech"),
    FactorPair("metals", "XME", "SPY", "metals and mining vs market"),
]


@dataclass(frozen=True)
class LeveragedFund:
    symbol: str
    leverage: float
    exposure: str
    reference: str  # the ETF or stock in our universe whose daily return stands in for the fund's index


LEVERAGED = [
    LeveragedFund("TQQQ", 3, "Nasdaq-100", "QQQ"),
    LeveragedFund("SQQQ", -3, "Nasdaq-100", "QQQ"),
    LeveragedFund("QLD", 2, "Nasdaq-100", "QQQ"),
    LeveragedFund("UPRO", 3, "S&P 500", "SPY"),
    LeveragedFund("SPXL", 3, "S&P 500", "SPY"),
    LeveragedFund("SPXU", -3, "S&P 500", "SPY"),
    LeveragedFund("SSO", 2, "S&P 500", "SPY"),
    LeveragedFund("SOXL", 3, "Semiconductors", "SMH"),
    LeveragedFund("SOXS", -3, "Semiconductors", "SMH"),
    LeveragedFund("TNA", 3, "Russell 2000", "IWM"),
    LeveragedFund("TZA", -3, "Russell 2000", "IWM"),
    LeveragedFund("TECL", 3, "Technology", "XLK"),
    LeveragedFund("FAS", 3, "Financials", "XLF"),
    LeveragedFund("LABU", 3, "Biotech", "XBI"),
    LeveragedFund("TMF", 3, "20+ year Treasuries", "TLT"),
    LeveragedFund("NVDL", 2, "NVDA", "NVDA"),
    LeveragedFund("TSLL", 2, "TSLA", "TSLA"),
    LeveragedFund("MSTU", 2, "MSTR", "MSTR"),
]

# Cboe indexes pulled as daily bars beside the ETFs: VIX and its 3-month version, and the 10-year
# yield (TNX is the yield times 10).
INDEXES = {"VIX": "CBOE", "VIX3M": "CBOE", "TNX": "CBOE"}

# Daily bars only: the aggregate bond ETF for the pension rebalance estimate and the leveraged funds' own prices.
# None of these are idea legs.
BARS_ONLY = ["AGG"] + [f.symbol for f in LEVERAGED]


def idea_universe() -> list[str]:
    """The daily brief's and the market regime's names: every fund, and the largest stocks only."""
    return ETFS + CONSTITUENTS


def screen_universe() -> list[str]:
    """Every fund and stock the swing screen checks, before basket members and earnings names are added."""
    return ETFS + CONSTITUENTS + INDEX_STOCKS


def bar_universe() -> list[str]:
    return ETFS + CONSTITUENTS + INDEX_STOCKS + BARS_ONLY
