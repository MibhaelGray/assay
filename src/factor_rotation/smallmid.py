"""The small/mid tier of the screen's universe (smallmid_stocks.json): `fr smallmid`.

The owner, 2026-12-05 (expanded from 2026-11-28's $600M-$3B / $25M tier): add US-listed operating companies worth
$600M to $10B that trade enough to be entered in settled regular hours inside the book's 0.5% spread cap (rules.py).
Recorded regular-hours spreads stay clean down into the $15M-$25M/day band, and the live spread gate catches any
individual wide quote.

What gets a name in, and what keeps it in:

    in     market value $600M to $10B, median daily dollar volume of $15M or more over 60 sessions, a close of $5 or
           more, and 200 sessions of history (the screen's 200-day average needs them)
    stays  market value $450M to $12B and a 60-session median of $10M or more

The 60-session median, not 20: a 20-session window in an earnings month flatters a name's volume (24 of 216 names
fell under the floor within three sessions of the 2026-11-24 list). The looser bar to stay keeps a name near an
edge from flipping in and out on each rebuild; each flip would change what the screen can list.

Market value, sector and industry come from Nasdaq's public stock screener; volume and price from Yahoo's daily
bars. No request carries anything about the owner or the book. Rebuild about once a month: `fr smallmid` shows
what would change, `fr smallmid --write` writes the file and pulls bar history for the names it adds. A rebuild
changes the screen's hash on every verdict after it (paper/versions.py).
"""

import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from . import bars
from .universe import BARS_ONLY, CONSTITUENTS, ETFS, INDEX_STOCK_INFO

log = logging.getLogger(__name__)

PATH = Path(__file__).with_name("smallmid_stocks.json")
LISTING = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&download=true"
AGENT = "Mozilla/5.0"

CAP = (600e6, 10e9)          # market value to get in
KEEP_CAP = (450e6, 12e9)     # and to stay
FLOOR = 15e6                 # median daily dollar volume over WINDOW sessions to get in
KEEP_FLOOR = 10e6            # and to stay
WINDOW = 60
MIN_PRICE = 5.0
MIN_SESSIONS = 200
MIN_LISTING = 3000           # Nasdaq lists about 7,000 stocks: fewer rows than this is a bad reply, not the market
MAX_SHRINK = 0.6             # a rebuild that keeps under this share of the names in the file is refused

# Not operating companies: funds, trusts, blank-check shells and property trusts, by Nasdaq's industry or by what
# the security is called. A symbol with anything but letters is a warrant, unit, right or preferred share.
NOT_OPERATING = {"Real Estate Investment Trusts", "Blank Checks", "Trusts Except Educational Religious and Charitable"}
NOT_COMMON = re.compile(r"\b(Warrants?|Units?|Rights?|Preferred|Notes|Debentures|Fund|Trust|Acquisition|Depositary)\b", re.I)


def _money(text) -> float:
    try:
        return float(re.sub(r"[^0-9.\-]", "", str(text)))
    except ValueError:
        return 0.0


def listing(tries: int = 3) -> list[dict]:
    """Every US-listed stock Nasdaq's screener knows: symbol, name, market value, country, sector, industry."""
    for attempt in range(tries):
        req = urllib.request.Request(LISTING, headers={"User-Agent": AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                rows = json.loads(r.read().decode("utf-8", errors="ignore"))["data"]["rows"]
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
            time.sleep(3 * 2 ** attempt)
    return [{"symbol": (r.get("symbol") or "").strip(), "name": (r.get("name") or "").strip(),
             "cap": _money(r.get("marketCap")), "country": r.get("country") or "", "sector": r.get("sector") or "",
             "industry": r.get("industry") or ""} for r in rows]


def operating(row: dict) -> bool:
    """An operating company's common stock, as far as the listing can tell."""
    return (row["symbol"].isalpha() and row["industry"] not in NOT_OPERATING and not NOT_COMMON.search(row["name"]))


def current() -> dict[str, dict]:
    """The names in the file now."""
    return json.loads(PATH.read_text())["stocks"] if PATH.exists() else {}


def taken() -> set[str]:
    """Names the universe already has in another fixed stock/fund list: ETFs, mega-cap constituents,
    index_stocks.json and foreign_stocks.json. Basket membership is orthogonal (a small/mid stock can also
    sit in a thematic basket without losing its smallmid tier)."""
    listed = {s for s, i in INDEX_STOCK_INFO.items() if i.get("index") != "smallmid"}
    return {*ETFS, *CONSTITUENTS, *BARS_ONLY, *listed}


def volumes(symbols: list[str]) -> dict[str, dict]:
    """symbol -> its latest close, sessions of history (up to a year) and median daily dollar volume over 20 and
    WINDOW sessions, from Yahoo's unadjusted daily bars. A name Yahoo has nothing for is left out."""
    import yfinance as yf
    out = {}
    for i in range(0, len(symbols), bars.CHUNK):
        tickers = {bars._ticker(s): s for s in symbols[i:i + bars.CHUNK]}
        with bars._yahoo:
            data = yf.download(list(tickers), period="1y", interval="1d", auto_adjust=False, group_by="ticker",
                               threads=True, timeout=15, progress=False)
        for ticker, symbol in tickers.items():
            if ticker not in data.columns.get_level_values(0):
                continue
            df = data[ticker].dropna(subset=["Close", "Volume"])
            if df.empty:
                continue
            dollars = df["Close"].astype(float) * df["Volume"].astype(float)
            out[symbol] = {"price": float(df["Close"].iloc[-1]), "sessions": int(len(df)),
                           "usd_volume_20d": float(dollars.tail(20).median()),
                           "usd_volume_60d": float(dollars.tail(WINDOW).median())}
    return out


def build(today: date | None = None, rows: list[dict] | None = None, vols=None, now: dict | None = None,
          have: set[str] | None = None) -> tuple[dict, dict]:
    """(the file's new contents, what changed). `rows`, `vols`, `now` and `have` stand in for the listing, the
    Yahoo pull, the file as it is and the names the universe already has, for the tests."""
    today = today or date.today()
    rows = listing() if rows is None else rows
    if len(rows) < MIN_LISTING and vols is None:
        raise ValueError(f"the listing came back with {len(rows)} rows; not rebuilding from that")
    now = current() if now is None else now
    have = taken() if have is None else have
    pool = {}
    for r in rows:
        s = r["symbol"]
        lo, hi = KEEP_CAP if s in now else CAP
        if s not in have and operating(r) and lo <= r["cap"] <= hi:
            pool[s] = r
    seen = (vols or volumes)(sorted(pool))
    stocks, left = {}, {}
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
            why = f"${v['usd_volume_60d'] / 1e6:.0f}M a day"
        else:
            stocks[s] = {"index": "smallmid", "name": r["name"], "sector": r["sector"], "industry": r["industry"],
                         "country": r["country"], "market_cap": round(r["cap"]), "price": round(v["price"], 2),
                         "usd_volume_20d": round(v["usd_volume_20d"]), "usd_volume_60d": round(v["usd_volume_60d"]),
                         "added": (now.get(s) or {}).get("added") or today.isoformat()}
            continue
        if s in now:
            left[s] = why
    for s in now:   # gone from the listing, outside the wider band, or now in the universe some other way
        if s not in stocks and s not in left:
            left[s] = "in the universe another way" if s in have else "no longer listed in the band"
    if now and len(stocks) < MAX_SHRINK * len(now):
        raise ValueError(f"the rebuild keeps {len(stocks)} of {len(now)} names; not writing that")
    doc = {
        "note": "US-listed operating companies worth $600M to $10B with a median daily dollar volume of $15M or more "
                "over 60 sessions, a close of $5 or more and 200 sessions of history, not already in the index, "
                "constituent or foreign lists (the owner, 2026-12-05). A name stays while it is worth $450M to $12B "
                "and trades $10M a day. Funds, trusts, blank-check shells and property trusts are left out. Market "
                "value, sector and industry from Nasdaq's screener; volume and price from Yahoo daily bars. Rebuilt "
                "by `fr smallmid --write` (smallmid.py).",
        "updated": today.isoformat(),
        "rules": {"cap": list(CAP), "keep_cap": list(KEEP_CAP), "floor_usd": FLOOR, "keep_floor_usd": KEEP_FLOOR,
                  "window_sessions": WINDOW, "min_price": MIN_PRICE, "min_sessions": MIN_SESSIONS},
        "stocks": stocks,
    }
    return doc, {"names": len(stocks), "added": sorted(set(stocks) - set(now)), "left": left, "pool": len(pool)}


def write(doc: dict) -> Path:
    from . import storage
    return storage.atomic_write_text(PATH, json.dumps(doc, indent=1) + "\n")
