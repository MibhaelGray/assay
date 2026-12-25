"""Earnings dates for the radar, from Yahoo Finance, in journal/reference/earnings.json.

Dates and EPS figures only: nothing here feeds scoring. yfinance is unofficial, so a name that fails keeps
its last good entry.
"""

import json
import logging
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

from . import journal, storage
from .config import NY
from .universe import CONSTITUENTS, FOREIGN_STOCKS, INDEX_STOCKS, SMALLMID_STOCKS

log = logging.getLogger(__name__)

PATH = journal.JOURNAL / "reference" / "earnings.json"
OPEN, CLOSE = time(9, 30), time(16, 0)


def _path():
    return PATH if journal.JOURNAL == Path("journal") else (journal.JOURNAL / "reference" / "earnings.json")


def load() -> dict:
    p = _path()
    if p.exists():
        return json.loads(p.read_text())
    fb = journal.ref_path("earnings.json")
    return json.loads(fb.read_text()) if fb.exists() else {"names": {}}


def symbols() -> list[str]:
    """Every basket member, every stock the active profile's screen covers, and any stock the paper book holds."""
    from . import profiles, smallcap
    from .market import basket_library
    from .paper import book
    from .universe import ETFS
    if profiles.is_smallcap():
        return sorted({*smallcap.symbols(), *(book.symbols_held() if book.ROOT.exists() else set())} - set(ETFS))
    members = [m["symbol"] for b in basket_library()["baskets"] for m in b["members"]]
    return sorted({*members, *CONSTITUENTS, *INDEX_STOCKS, *FOREIGN_STOCKS, *SMALLMID_STOCKS,
                   *(book.symbols_held() if book.ROOT.exists() else set())} - set(ETFS))


def session(ts: pd.Timestamp) -> str:
    t = ts.tz_convert(NY).time()
    if t == time(0, 0):
        return "unknown"
    return "before_open" if t < OPEN else "after_close" if t >= CLOSE else "during"


def _num(v) -> float | None:
    return None if pd.isna(v) else round(float(v), 2)


def _dates(symbol: str) -> list[dict] | None:
    import yfinance as yf
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            df = yf.Ticker(symbol.replace(" ", "-")).get_earnings_dates(limit=6)
    except Exception as e:
        log.warning("earnings_failed symbol=%s error=%r", symbol, e)
        return None
    if df is None or df.empty:
        log.warning("earnings_empty symbol=%s", symbol)
        return None
    rows = []
    for ts, r in df.sort_index().iterrows():
        rows.append({"date": ts.tz_convert(NY).date().isoformat(), "session": session(ts),
                     "eps_estimate": _num(r.get("EPS Estimate")), "eps_reported": _num(r.get("Reported EPS")),
                     "surprise_pct": _num(r.get("Surprise(%)"))})
    return rows


# Yahoo starts refusing after about 500 quick calls (2026-11-12), so a night's pull is kept near 400:
# - the core names (the largest stocks, basket members, anything the paper book holds) every night, as before;
# - from the wider swing tier (universe.INDEX_STOCKS), any name with no dates yet or a report within REPORT_WINDOW
#   days either side of today, then the names pulled longest ago, up to WIDE_PER_NIGHT in all.
# Each name's last good pull is kept in `pulled`; a name that fails keeps its last good dates. Names that fail are
# tried again, fewer at a time, after a pause.
WORKERS = 4
RETRIES = ((30, 2), (90, 1))   # (seconds to wait, workers) for each retry pass
WIDE_PER_NIGHT = 150
MAX_PER_NIGHT = 350            # hard cap under Yahoo's ~500-call throttle (baskets + 31d proposals grew core > 1,200)
REPORT_WINDOW = (3, 10)        # days before today, days after


def _open_legs() -> set[str]:
    from .paper import book
    if not book.ROOT.exists():
        return set()
    return {leg["symbol"] for t in book.open_trades() for leg in t["legs"]}


def _due(names: list[str], kept: dict, pulled: dict, today) -> list[str]:
    """The names to pull tonight, capped at MAX_PER_NIGHT so Yahoo's ~500-call throttle is never tripped:
    open paper-book legs first, then unpulled or near-report names (core before wide), then stalest."""
    from . import profiles
    lo, hi = today - timedelta(days=REPORT_WINDOW[0]), today + timedelta(days=REPORT_WINDOW[1])

    def near(s: str) -> bool:
        return any(lo <= date.fromisoformat(r["date"]) <= hi for r in kept.get(s, []))

    if profiles.is_smallcap():
        urgent = [s for s in names if s not in kept or near(s)]
        stale = sorted((s for s in names if s not in urgent), key=lambda s: (pulled.get(s, ""), s))
        return (urgent + stale)[:WIDE_PER_NIGHT]

    core_set = _core()
    wide = ({*INDEX_STOCKS, *FOREIGN_STOCKS, *SMALLMID_STOCKS}) - core_set
    core = [s for s in names if s not in wide]
    rest = [s for s in names if s in wide]
    urgent = [s for s in rest if s not in kept or near(s)]
    stale = sorted((s for s in rest if s not in urgent), key=lambda s: (pulled.get(s, ""), s))
    batch = core + (urgent + stale)[:WIDE_PER_NIGHT]
    if len(batch) <= MAX_PER_NIGHT:
        return batch
    # When core itself has grown past MAX_PER_NIGHT, prioritize open book legs, unpulled/near-report names, then stalest.
    held_now = _open_legs()
    first = [s for s in names if s in held_now]
    first_set = set(first)
    missing = sorted((s for s in names if s not in first_set and s not in kept), key=lambda s: (s not in core_set, s))
    soon = sorted((s for s in names if s not in first_set and s in kept and near(s)), key=lambda s: (s not in core_set, pulled.get(s, ""), s))
    picked = first_set | set(missing) | set(soon)
    rest_stale = sorted((s for s in names if s not in picked), key=lambda s: (pulled.get(s, ""), s not in core_set, s))
    return (first + missing + soon + rest_stale)[:MAX_PER_NIGHT]


def _core() -> set[str]:
    from .market import basket_library
    from .paper import book
    members = {m["symbol"] for b in basket_library()["baskets"] for m in b["members"]}
    return {*members, *CONSTITUENTS, *(book.symbols_held() if book.ROOT.exists() else set())}


KEEP_DAYS = 14   # a report this recent that Yahoo stops listing is kept from the last pull


def merge(new: list[dict], old: list[dict], today) -> list[dict]:
    """New rows, plus any report from the last pull dated in the KEEP_DAYS before today, or today, that the new rows
    leave out. On 2026-11-17 Yahoo listed Nvidia's report that afternoon and dropped it from the 6:00 PM CT pull, an hour
    after it reported, so the Earnings view lost it. A kept row is skipped when the new rows have a report within 10
    days of it (Yahoo moved the date rather than dropped it)."""
    have = [date.fromisoformat(r["date"]) for r in new]
    extra = []
    for r in old:
        d = date.fromisoformat(r["date"])
        if today - timedelta(days=KEEP_DAYS) <= d <= today and not any(abs((d - h).days) <= 10 for h in have):
            extra.append(r)
    return sorted([*new, *extra], key=lambda r: r["date"])


def pull(sleep=None, now=None) -> dict:
    from time import sleep as _sleep
    sleep = sleep or _sleep
    now = now or datetime.now(NY)
    old = load()
    kept, pulled = old.get("names", {}), old.get("pulled", {})
    names = symbols()
    todo = _due(names, kept, pulled, now.date())
    if len(todo) >= 10:
        with ThreadPoolExecutor(max_workers=min(WORKERS, 3)) as pool:
            got = dict(zip(todo[:3], pool.map(_dates, todo[:3])))
        if all(rows is None for rows in got.values()):
            dest = _path()
            log.warning("earnings_aborted_offline names=%d", len(todo))
            return {"path": str(dest), "names": len(kept), "pulled": len(todo), "failed": sorted(todo), "offline": True}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            got.update(dict(zip(todo[3:], pool.map(_dates, todo[3:]))))
    else:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            got = dict(zip(todo, pool.map(_dates, todo)))
    for wait, workers in RETRIES:
        again = [s for s, rows in got.items() if rows is None]
        if not again:
            break
        log.info("earnings_retry names=%d wait=%ds", len(again), wait)
        sleep(wait)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            got.update(dict(zip(again, pool.map(_dates, again))))
    failed = sorted(s for s, rows in got.items() if rows is None)
    stamp = now.isoformat(timespec="seconds")
    wanted = set(names)
    got = {s: (merge(rows, kept.get(s, []), now.date()) if rows is not None else None) for s, rows in got.items()}
    payload = {"pulled_at": stamp, "source": "Yahoo Finance via yfinance",
               "names": {s: got[s] if got.get(s) is not None else kept[s] for s in sorted(wanted)
                         if got.get(s) is not None or s in kept},
               "pulled": {s: stamp if got.get(s) is not None else pulled[s] for s in sorted(wanted)
                          if got.get(s) is not None or s in pulled},
               "failed": failed}
    dest = _path()
    storage.atomic_write_text(dest, json.dumps(payload, indent=1) + "\n")
    return {"path": str(dest), "names": len(payload["names"]), "pulled": len(todo), "failed": failed}
