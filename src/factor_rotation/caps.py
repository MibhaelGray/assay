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
    from . import profiles, smallcap

    p = PATH if PATH.exists() else journal.ref_path("market_caps.json")
    doc = json.loads(p.read_text()) if p.exists() else {"caps": {}}
    if profiles.is_smallcap():
        caps = dict(doc.get("caps") or {})
        for sym, info in smallcap.stocks().items():
            if sym not in caps and info.get("market_cap"):
                caps[sym] = {"cap": info["market_cap"], "as_of": info.get("added")}
        return {**doc, "caps": caps}
    return doc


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
          now: dict | None = None, *, use_meridian: bool = False) -> tuple[dict, dict]:
    """(the file's new contents, what happened). `rows`, `ask`, `want` and `now` stand in for the listing, the
    Yahoo fallback, the universe's names and the file as it is, for the tests.

    When `use_meridian=True`, prefers exact daily Sharadar market caps from Meridian (`DAILY.parquet`, scaled
    from `$M` to `$`) before falling back to Nasdaq / Yahoo.
    """
    from . import meridian, smallmid

    today_d = today or date.today()
    today_s = today_d.isoformat()
    meridian_map: dict[str, dict] = {}
    if use_meridian:
        try:
            meridian_map = meridian.market_caps(today_d)
        except Exception as e:  # noqa: BLE001
            log.warning("caps_meridian_failed error=%r", e)
    listed = _listed(smallmid.listing() if rows is None else rows) if (rows is not None or not meridian_map) else {}
    want = names() if want is None else want
    was = (load() if now is None else now).get("caps", {})
    caps, kept, missing = {}, [], []
    for s in want:
        m_row = meridian_map.get(meridian.norm_ticker(s)) if meridian_map else None
        if m_row and m_row.get("cap"):
            caps[s] = {"cap": round(m_row["cap"]), "as_of": m_row.get("as_of") or today_s, "source": "meridian_sharadar"}
        elif s in listed:
            caps[s] = {"cap": round(listed[s]), "as_of": today_s, "source": "nasdaq"}
        elif (v := (ask or _yahoo)(s)) is not None:
            caps[s] = {"cap": round(v), "as_of": today_s, "source": "yahoo"}
        elif s in was:
            caps[s] = was[s]
            kept.append(s)
        else:
            missing.append(s)
    fresh = len(caps) - len(kept)
    if want and fresh < MIN_COVER * len(want):
        raise ValueError(f"the pull valued {fresh} of {len(want)} names; not writing that")
    doc = {
        "note": "Market value in dollars of every stock the screen can list, from Meridian Sharadar DAILY or Nasdaq's "
                "stock screener (Yahoo for the few neither lists); the whole company for a foreign listing. Refreshed "
                "via `fr caps` (caps.py) and stamped on every verdict and screen hit. No pass is shown it.",
        "updated": today_s,
        "caps": dict(sorted(caps.items())),
    }
    return doc, {
        "names": len(caps),
        "kept_old": kept,
        "missing": missing,
        "from_meridian": sum(1 for c in caps.values() if c.get("source") == "meridian_sharadar"),
        "from_yahoo": sorted(s for s, c in caps.items() if c.get("source") == "yahoo" and c.get("as_of") == today_s),
    }


def write(doc: dict):
    from . import storage
    return storage.atomic_write_text(PATH, json.dumps(doc, indent=1) + "\n")


def of(name: str, kind: str = "stock", doc: dict | None = None) -> float | None:
    """A stock's market value at the last (about monthly) pull, or None: a fund, a basket, a pair, or a name the file doesn't have."""
    if kind in ("etf", "basket", "factor"):
        return None
    c = (load() if doc is None else doc).get("caps", {}).get(name)
    return c["cap"] if c else None


# --- a stock's value on the day of a verdict -------------------------------------------------------------------------
#
# A pull is about monthly, and a verdict wants the value on its own day. So the table (paper/dataset.py) scales a
# value from the day it was pulled to the last session before the verdict by the stock's price change between the
# two: exact unless the share count changed in between. Verdicts recorded before 2026-11-29 carry no stamp; they
# are looked up once (`fr caps --past`, PAST below) from the current pull, scaled the same way and, where Yahoo
# keeps a share-count history, corrected for shares issued or bought back since (the owner, 2026-11-29: look the
# old ones up, don't estimate them).

PAST = journal.JOURNAL / "reference" / "market_caps_past.json"
SPLIT = 0.2   # a change this large in a stock's close/raw_close factor between two days is a split, not a dividend


def _closes(px) -> dict[str, list[tuple[str, float, float | None]]]:
    """symbol -> [(day, adjusted close, raw close)], oldest first, from daily bars."""
    if px.empty:
        return {}
    raw = "raw_close" in px.columns
    out = {}
    for s, g in px.sort_values("date").groupby("symbol"):
        out[s] = [(d.date().isoformat(), float(c), (float(r) if raw and r == r else None))
                  for d, c, r in zip(g["date"], g["close"], g["raw_close"] if raw else g["close"])]
    return out


def price_ratio(bars_: list[tuple], session: str, as_of: str) -> tuple[float, bool] | None:
    """(price on the last session before `session` over price on the last session up to `as_of`, whether the stock
    split in between). None when either day has no bar."""
    then = [b for b in bars_ if b[0] < session]
    ref = [b for b in bars_ if b[0] <= as_of]
    if not then or not ref:
        return None
    (_, c1, r1), (_, c0, r0) = then[-1], ref[-1]
    if not r1 or not r0:
        return c1 / c0, False
    split = abs((c1 / r1) / (c0 / r0) - 1) > SPLIT
    return (c1 / c0 if split else r1 / r0), split


def on_day(cap: float, as_of: str | None, session: str, bars_: list[tuple] | None) -> float:
    """A value pulled on `as_of`, as it stood on the last session before `session`. Unscaled when the day it was
    pulled isn't known or the stock has no bars."""
    r = price_ratio(bars_, session, as_of) if as_of and bars_ else None
    return round(cap * r[0]) if r else round(cap)


def _share_ratio(symbol: str, session: str, as_of: str) -> float | None:
    """Shares outstanding before `session` over shares on `as_of`, from Yahoo's history; None when it keeps none."""
    import warnings
    from datetime import timedelta

    import yfinance as yf
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with bars._yahoo:
                sh = yf.Ticker(bars._ticker(symbol)).get_shares_full(
                    start=(date.fromisoformat(session) - timedelta(days=30)).isoformat(),
                    end=(date.fromisoformat(as_of) + timedelta(days=1)).isoformat())
    except Exception as e:  # noqa: BLE001 - yfinance raises anything
        log.warning("shares_failed symbol=%s error=%r", symbol, e)
        return None
    if sh is None or len(sh) == 0:
        return None
    sh = sh[~sh.index.duplicated(keep="last")].sort_index()
    days = [d.date().isoformat() for d in sh.index]
    then = [v for d, v in zip(days, sh.values) if d < session]
    ref = [v for d, v in zip(days, sh.values) if d <= as_of]
    if not then or not ref or not ref[-1]:
        return None
    return float(then[-1]) / float(ref[-1])


def load_past() -> dict:
    return json.loads(PAST.read_text()) if PAST.exists() else {"caps": {}}


def past_of(name: str, session: str, doc: dict | None = None) -> float | None:
    return ((load_past() if doc is None else doc).get("caps", {}).get(name) or {}).get(session)


def build_past(verdicts: list[dict] | None = None, shares=None, px=None, doc: dict | None = None) -> tuple[dict, dict]:
    """(market_caps_past.json's contents, what happened): the value on its own day of every stock verdict that was
    recorded without one. `verdicts`, `shares`, `px` and `doc` stand in for the recorded verdicts, Yahoo's share
    history, the daily bars and the current pull, for the tests."""
    if verdicts is None:
        from .paper import proposals
        verdicts = proposals.every()
    doc = load() if doc is None else doc
    todo = sorted({(p["name"], p["session"]) for p in verdicts
                   if p.get("kind") == "stock" and p.get("market_cap") is None and p["name"] in doc.get("caps", {})})
    unknown = sorted({p["name"] for p in verdicts if p.get("kind") == "stock" and p.get("market_cap") is None
                      and p["name"] not in doc.get("caps", {})})
    closes = _closes(bars.load(sorted({n for n, _ in todo})) if px is None else px)
    out: dict[str, dict[str, int]] = {}
    with_shares, price_only, unscaled, splits = set(), set(), set(), set()
    for name, session in todo:
        c = doc["caps"][name]
        r = price_ratio(closes.get(name) or [], session, c["as_of"])
        if r is None:
            unscaled.add(name)
            value = c["cap"]
        else:
            ratio, split = r
            value = c["cap"] * ratio
            sr = None if split else (shares or _share_ratio)(name, session, c["as_of"])
            if split:
                splits.add(name)
            if sr and 0.5 < sr < 2:          # outside that, the history is wrong or a split the bars didn't show
                value *= sr
                with_shares.add(name)
            else:
                price_only.add(name)
        out.setdefault(name, {})[session] = round(value)
    result = {
        "note": "The market value, on the last session before its verdict, of every stock judged before market values "
                "were stamped (2026-11-29): the current pull scaled by the stock's price change since, and by its "
                "change in shares outstanding where Yahoo keeps a history. Built once by `fr caps --past` (caps.py).",
        "built": date.today().isoformat(),
        "price_only": sorted(price_only - with_shares), "unscaled": sorted(unscaled), "split": sorted(splits),
        "caps": dict(sorted(out.items())),
    }
    return result, {"verdicts": len(todo), "names": len(out), "with_share_history": len(with_shares),
                    "price_only": len(price_only - with_shares), "unscaled": sorted(unscaled), "split": sorted(splits),
                    "not_in_the_pull": unknown}


def write_past(doc: dict):
    from . import storage
    return storage.atomic_write_text(PAST, json.dumps(doc, indent=1) + "\n")
