"""Market value of every stock in the universe (journal/reference/market_caps.json): `fr caps`.

The owner, 2026-11-29: record each stock's market value, and stamp it on every verdict and every screen hit, so
results can be cut by size on any bands later. Nothing here feeds the screen's ranking or the judge: no pass is
shown a market value.

From Nasdaq's public stock screener, the listing the small/mid tier is built from (smallmid.listing): one request
for every US-listed stock, carrying nothing about the owner or the book. The few names it doesn't list (four on
2026-11-28) are asked of Yahoo one by one. A name neither has keeps its last value; the file says how old each
value is. Funds, baskets and factor pairs have no market value.

The value is Nasdaq's: the last sale times the shares it counts, which for a foreign listing is the whole company
(TSM came back at $1.77 trillion).

Refreshed by hand about once a month, not nightly (the owner, 2026-11-29: size bands don't need a fresh number):
`fr caps`, or `fr smallmid --write`, which refreshes it from the same listing as it rebuilds the small/mid tier.
So a stamp is the value at the last pull, up to a month or so old; each value's `as_of` in the file says when.
"""

import json
import logging
from datetime import date

from . import bars, journal

log = logging.getLogger(__name__)

PATH = journal.JOURNAL / "reference" / "market_caps.json"
MIN_COVER = 0.9   # a pull that values under this share of the names is a bad reply: the file is left as it was


def load() -> dict:
    return json.loads(PATH.read_text()) if PATH.exists() else {"caps": {}}


def names() -> list[str]:
    """Every stock the screen can list, and any the paper book holds: the names earnings dates are kept for."""
    from . import earnings
    return earnings.symbols()


def _listed(rows: list[dict]) -> dict[str, float]:
    """symbol, as the universe writes it -> market value. Nasdaq writes a share class as BRK/B; the universe, BRK B."""
    return {r["symbol"].replace("/", " "): r["cap"] for r in rows if r["cap"] > 0}


def _yahoo(symbol: str) -> float | None:
    import yfinance as yf
    try:
        with bars._yahoo:
            v = yf.Ticker(bars._ticker(symbol)).fast_info["market_cap"]
        return float(v) if v and v > 0 else None
    except Exception as e:  # noqa: BLE001 - yfinance raises anything; the name keeps its last value
        log.warning("cap_failed symbol=%s error=%r", symbol, e)
        return None


def build(today: date | None = None, rows: list[dict] | None = None, ask=None, want: list[str] | None = None,
          now: dict | None = None) -> tuple[dict, dict]:
    """(the file's new contents, what happened). `rows`, `ask`, `want` and `now` stand in for the listing, the
    Yahoo fallback, the universe's names and the file as it is, for the tests."""
    from . import smallmid

    today = (today or date.today()).isoformat()
    listed = _listed(smallmid.listing() if rows is None else rows)
    want = names() if want is None else want
    was = (load() if now is None else now).get("caps", {})
    caps, kept, missing = {}, [], []
    for s in want:
        if s in listed:
            caps[s] = {"cap": round(listed[s]), "as_of": today, "source": "nasdaq"}
        elif (v := (ask or _yahoo)(s)) is not None:
            caps[s] = {"cap": round(v), "as_of": today, "source": "yahoo"}
        elif s in was:
            caps[s] = was[s]
            kept.append(s)
        else:
            missing.append(s)
    fresh = len(caps) - len(kept)
    if want and fresh < MIN_COVER * len(want):
        raise ValueError(f"the pull valued {fresh} of {len(want)} names; not writing that")
    doc = {
        "note": "Market value in dollars of every stock the screen can list, from Nasdaq's stock screener (Yahoo for "
                "the few it doesn't list); the whole company for a foreign listing. Refreshed by hand about monthly "
                "(`fr caps`, or with `fr smallmid --write`; caps.py) and stamped on every verdict and screen hit. "
                "No pass is shown it.",
        "updated": today,
        "caps": dict(sorted(caps.items())),
    }
    return doc, {"names": len(caps), "kept_old": kept, "missing": missing,
                 "from_yahoo": sorted(s for s, c in caps.items() if c["source"] == "yahoo" and c["as_of"] == today)}


def write(doc: dict):
    from . import storage
    return storage.atomic_write_text(PATH, json.dumps(doc, indent=1) + "\n")


def of(name: str, kind: str = "stock", doc: dict | None = None) -> float | None:
    """A stock's market value at the last (about monthly) pull, or None: a fund, a basket, a pair, or a name the file doesn't have."""
    if kind in ("etf", "basket", "factor"):
        return None
    c = (load() if doc is None else doc).get("caps", {}).get(name)
    return c["cap"] if c else None
