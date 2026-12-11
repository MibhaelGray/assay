"""Daily and 15-minute bars from Yahoo Finance.

Daily bars are adjusted for splits and dividends, so close-to-close returns are total returns, which matters
for pairs with very different yields (XLU vs XLK, HYG vs IEF). Within a day open and close share one factor,
so open-to-close returns are unaffected. History is rewritten on each pull because adjustment changes it.

Yahoo can miss a split on its first day, which shows as a fake crash. `_fix_fresh_split` repairs that for
ETFs; any other implausible move is reported as `suspect`, not changed.
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from . import storage
from .calendars import NYSE
from .config import NY
from .universe import ETFS

log = logging.getLogger(__name__)

INDEXES = {"VIX": "^VIX", "VIX3M": "^VIX3M", "TNX": "^TNX"}
SCALE = {"TNX": 10}  # stored as yield × 10, as elsewhere in the project
SUSPECT_MOVE = 0.40
CHUNK = 100
PULL_THREADS = 40    # Yahoo answers one request per symbol; 311 names take 5.6 s at yfinance's default and 2.6 s at 40
PULL_TIMEOUT = 3     # yfinance's default is 10 s, so one dropped reply held up a whole refresh
OVERLAP_TOLERANCE = 0.002
QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
QUOTE_FIELDS = "regularMarketOpen,regularMarketDayHigh,regularMarketDayLow,regularMarketPrice,regularMarketVolume,regularMarketTime"
_read_cache: dict[str, tuple[int, pd.DataFrame]] = {}
_close_cache: dict[str, tuple[pd.DataFrame, np.ndarray, np.ndarray]] = {}
_yahoo = threading.Lock()  # yf.download keeps its results in shared state, so one call at a time


def bars_path(symbol: str) -> str:
    return f"bars_daily/symbol={symbol.replace(' ', '_')}.parquet"


def _ticker(symbol: str) -> str:
    return INDEXES.get(symbol, symbol.replace(" ", "-").replace(".", "-"))


def _read(path: str) -> pd.DataFrame | None:
    """A stored file, from memory when it hasn't changed on disk. One dashboard build asks for the same files hundreds
    of times. Treat the result as read-only."""
    stamp = storage.stamp(path)
    if stamp is None:
        return None
    hit = _read_cache.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    df = storage.read(path)
    _read_cache[path] = (stamp, df)
    return df


def _store(df: pd.DataFrame, path: str) -> None:
    storage.write(df, path)
    _read_cache[path] = (storage.stamp(path), df)


def load(symbols: list[str]) -> pd.DataFrame:
    frames = [df for s in symbols if (df := _read(bars_path(s))) is not None]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _fix_fresh_split(symbol: str, df: pd.DataFrame) -> pd.DataFrame:
    """Scale an ETF's history when its latest day dropped by a whole-number multiple, as a missed split does."""
    if symbol not in ETFS or len(df) < 2:
        return df
    prev, last = df["close"].iloc[-2], df["close"].iloc[-1]
    if not last / prev - 1 <= -SUSPECT_MOVE:
        return df
    ratio = round(prev / last)
    if ratio < 2 or abs(prev / last / ratio - 1) > 0.15:
        return df
    log.warning("split_repaired symbol=%s ratio=%d", symbol, ratio)
    df = df.copy()
    df.loc[df.index[:-1], ["open", "high", "low", "close"]] /= ratio
    df.loc[df.index[:-1], "volume"] *= ratio
    return df


def _frame(symbol: str, raw: pd.DataFrame, repair: bool = True) -> pd.DataFrame:
    cols = raw.rename(columns=str.lower)
    want = ["open", "high", "low", "close", "volume"]
    has_adj = "adj close" in cols.columns
    # Yahoo's "Close" is already split-adjusted, so `raw_close` (the price as it traded that day, which fills and
    # pass marks are compared against) has to put the splits back: each day's close times every split ratio after
    # it. Without the "Stock Splits" column (a pull made without actions) a split stays invisible, as it was before.
    splits = cols["stock splits"].astype(float) if "stock splits" in cols.columns else None
    df = cols[want + (["adj close"] if has_adj else [])].dropna(subset=["open", "close"]).copy()
    if df.empty:
        return df
    close = df["close"].astype(float)
    later_splits = pd.Series(1.0, index=df.index)
    if splits is not None:
        ratio = splits.where(splits > 0, 1.0).fillna(1.0)
        after = ratio[::-1].cumprod()[::-1].shift(-1, fill_value=1.0)   # product of the ratios strictly after each day
        later_splits = after.reindex(df.index).fillna(1.0)
    df["raw_close"] = close * later_splits
    if has_adj:
        adj = df.pop("adj close").astype(float)
        valid = close > 0
        factor = (adj / close).where(valid, 1.0).fillna(1.0)   # dividends only: both are split-adjusted
        for col in ("open", "high", "low"):
            df[col] = df[col].astype(float) * factor
        df["close"] = adj.where(adj.notna(), close)
    df = df.rename_axis("date").reset_index()
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
    df[["open", "high", "low", "close", "raw_close"]] *= SCALE.get(symbol, 1)
    df.insert(0, "symbol", symbol)
    return _fix_fresh_split(symbol, df) if repair else df


def _expected_sessions(start: date, end: date) -> list[date]:
    if start >= end:
        return []
    return [d.date() for d in NYSE.valid_days(start, end)]


def missing_sessions(df: pd.DataFrame, lookback: int = 20) -> list[date]:
    """NYSE trading sessions missing inside the tail of a symbol's daily bars (last `lookback` sessions)."""
    if df is None or len(df) < 2:
        return []
    dates = sorted(pd.to_datetime(df["date"]).dt.date.unique())
    tail = dates[-min(lookback, len(dates)):]
    expected = _expected_sessions(tail[0], tail[-1])
    have = set(tail)
    return [d for d in expected if d not in have]


def _repair_gaps_from_intraday(symbol: str, df: pd.DataFrame, lookback: int = 20) -> pd.DataFrame:
    """Fill recent daily-bar holes from stored 5-minute regular-session bars when available, and log any remaining hole."""
    gaps = missing_sessions(df, lookback=lookback)
    if not gaps:
        return df
    log.warning("bars_gap_detected symbol=%s missing=%s", symbol, [d.isoformat() for d in gaps])
    intra = _read(intraday_path(symbol))
    if intra is None or intra.empty:
        return df
    sub = intra.copy()
    sub["ny"] = pd.DatetimeIndex(sub["at"]).tz_convert(NY)
    sub["day"] = sub["ny"].dt.date
    med_vol = float(df["volume"].tail(20).median()) if "volume" in df.columns and not df.empty else 0.0
    added = []
    for g in gaps:
        day_bars = sub[sub["day"] == g].sort_values("ny")
        if len(day_bars) < 5:
            continue
        closes = day_bars["close"].astype(float)
        added.append({
            "symbol": symbol,
            "date": pd.Timestamp(g),
            "open": float(closes.iloc[0]),
            "high": float(closes.max()),
            "low": float(closes.min()),
            "close": float(closes.iloc[-1]),
            "volume": med_vol,
            "raw_close": float(closes.iloc[-1]),
        })
    if not added:
        return df
    cols = list(df.columns)
    patch = pd.DataFrame(added)[cols]
    out = pd.concat([df, patch], ignore_index=True).sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    log.warning("bars_gap_repaired symbol=%s filled=%s", symbol, [a["date"].date().isoformat() for a in added])
    return out


def _save(symbol: str, df: pd.DataFrame) -> bool:
    """Write a pull unless it holds less than we already have, so a bad or truncated response can't wipe history."""
    path = bars_path(symbol)
    if df.empty:
        return False
    if storage.exists(path):
        existing = storage.read(path)
        if not existing.empty:
            if pd.to_datetime(existing["date"]).max() > df["date"].max():
                log.warning("bars_older_than_stored symbol=%s", symbol)
                return False
            if len(existing) >= 20 and len(df) < max(5, len(existing) // 2):
                log.warning("bars_truncated_refused symbol=%s stored=%d incoming=%d", symbol, len(existing), len(df))
                return False
    df = _repair_gaps_from_intraday(symbol, df)
    _store(df, path)
    return True


def _suspect(df: pd.DataFrame) -> bool:
    return len(df) > 1 and bool((df["close"].pct_change().tail(5).abs() >= SUSPECT_MOVE).any())


def _merge_recent(new: pd.DataFrame, stored: pd.DataFrame) -> pd.DataFrame | None:
    """The stored history with its last days replaced by a short pull, or None when the two don't line up and the
    name needs its full history again: too little overlap, or a dividend or split that re-based past prices. The
    newest day is left out of the comparison because it may be part-finished."""
    if new.empty or stored.empty or new["date"].max() < stored["date"].max():
        return None
    old = stored.assign(date=pd.to_datetime(stored["date"]))
    if "raw_close" in new.columns and "raw_close" not in old.columns:
        old = old.assign(raw_close=old["close"])
    both = new[new["date"] < new["date"].max()].merge(old[["date", "close"]], on="date", suffixes=("", "_old"))
    if both.empty or ((both["close"] / both["close_old"] - 1).abs() > OVERLAP_TOLERANCE).any():
        return None
    merged = pd.concat([old[old["date"] < new["date"].min()], new], ignore_index=True)
    if missing_sessions(merged):
        return None
    return None if new["symbol"].iloc[0] not in INDEXES and _suspect(merged) else merged


def collect_recent(symbols: list[str], days: int = 5) -> dict:
    """The dashboard's quick pull: the last few days for every name, merged into its stored history. Anything that
    doesn't line up gets the full pull, which also repairs splits and reports suspect moves. The 4:30 PM job still
    pulls five full years, so dividend adjustments reach the older history every night."""
    import yfinance as yf
    tickers = {_ticker(s): s for s in symbols}

    def pull(names: list[str]) -> dict[str, pd.DataFrame]:
        with _yahoo:
            data = yf.download(names, period=f"{days}d", interval="1d", auto_adjust=False, actions=True, group_by="ticker",
                               threads=PULL_THREADS, timeout=PULL_TIMEOUT, progress=False)
        columns = set(data.columns.get_level_values(0)) if not data.empty else set()
        return {t: f for t in names if t in columns and not (f := _frame(tickers[t], data[t], repair=False)).empty}

    all_tickers = list(tickers)
    if len(all_tickers) >= 10:
        probe = pull(all_tickers[:3])
        if not probe:
            log.warning("recent_bars_aborted_offline symbols=%d", len(symbols))
            return {"symbols": len(symbols), "full": [], "failed": list(symbols), "suspect": []}
        got = probe | pull(all_tickers[3:])
    else:
        got = pull(all_tickers)
    if late := [t for t in tickers if t not in got]:
        got |= pull(late)

    def merge(ticker: str) -> str | None:
        """Merges one name and returns it if it needs the full pull."""
        symbol, path = tickers[ticker], bars_path(tickers[ticker])
        stored = _read(path) if ticker in got else None
        merged = _merge_recent(got[ticker], stored) if stored is not None else None
        if merged is None:
            return symbol
        _store(merged, path)
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        full = [s for s in pool.map(merge, tickers) if s]
    stats = collect(full) if full else {"failed": [], "suspect": []}
    log.info("recent_bars_done symbols=%d full=%d", len(symbols), len(full))
    return {"symbols": len(symbols), "full": full, "failed": stats["failed"], "suspect": stats["suspect"]}


@lru_cache(maxsize=64)
def _session_before(day: date) -> date:
    return NYSE.valid_days(day - timedelta(days=10), day - timedelta(days=1))[-1].date()


QUOTE_CHUNK = 200
QUOTE_THREADS = 8


def _quotes(tickers: list[str], fields: str = QUOTE_FIELDS) -> dict[str, dict]:
    """Yahoo's bulk quote, chunked so large universes stay well under URL length limits. Through the signed-in
    session yfinance keeps; any failure returns what succeeded so missing names take the 5-day pull instead.

    More than one chunk is asked for at once. Yahoo takes 0.1 to 0.2 s over each 200-name chunk, so the baskets'
    1,064 names took 0.8 to 1.2 s one chunk after another and 0.15 to 0.3 s together (measured 2026-12-07). The
    threads are new each call, as the caller's own thread is for a single chunk, so none carries a connection or
    cookies from before Yahoo last changed the sign-in. With no network every chunk fails at once."""
    batches = [tickers[i:i + QUOTE_CHUNK] for i in range(0, len(tickers), QUOTE_CHUNK)]
    out: dict[str, dict] = {}
    with _yahoo:
        if len(batches) > 1:
            with ThreadPoolExecutor(max_workers=min(len(batches), QUOTE_THREADS)) as pool:
                answers = list(pool.map(lambda batch: _quote_batch(batch, fields), batches))
        else:
            answers = [_quote_batch(batch, fields) for batch in batches]
        for i, got in enumerate(answers):
            if isinstance(got, Exception):
                log.warning("bulk_quote_failed batch=%d error=%r", i, got)
            else:
                out.update(got)
    return out


def _quote_batch(batch: list[str], fields: str) -> dict[str, dict] | Exception:
    from yfinance.data import YfData

    try:
        body = YfData().get_raw_json(QUOTE_URL, params={"symbols": ",".join(batch), "fields": fields}, timeout=PULL_TIMEOUT)
        return {q["symbol"]: q for q in body["quoteResponse"]["result"]}
    except Exception as e:
        return e


def _quote_bar(symbol: str, q: dict) -> dict | None:
    """One quote as a daily bar, or None if it's incomplete. Yahoo's open can sit outside its day range, because the
    two come from different feeds, so the range is widened to hold it."""
    o, h, l, c, t = (q.get(f"regularMarket{f}") for f in ("Open", "DayHigh", "DayLow", "Price", "Time"))
    if not all((o, h, l, c, t)):
        return None
    k = SCALE.get(symbol, 1)
    return {"symbol": symbol, "date": pd.Timestamp(datetime.fromtimestamp(t, NY).date()), "open": o * k,
            "high": max(o, h, c) * k, "low": min(o, l, c) * k, "close": c * k, "raw_close": c * k,
            "volume": float(q.get("regularMarketVolume") or 0)}


def _place_quote(bar: dict, stored: pd.DataFrame, today: date) -> str | None:
    """Where a quote goes in the stored history: "same" when it is nothing new, which includes every name before the
    open, "replace" when today's bar is already stored, "add" when it follows the last one, and None when it can't
    be placed: the store is behind by more than a session, or the move is big enough to be a split."""
    day, last = bar["date"].date(), stored["date"].iloc[-1].date()
    if day < last or (day == last and day != today):
        return "same"
    if day != today or (day > last and _session_before(day) != last):
        return None
    before = stored["close"].iloc[:-1] if day == last else stored["close"]
    if bar["symbol"] not in INDEXES and len(before) and abs(bar["close"] / before.iloc[-1] - 1) >= SUSPECT_MOVE:
        return None
    return "replace" if day == last else "add"


def _merge_quote(bar: dict, stored: pd.DataFrame, today: date) -> pd.DataFrame | None:
    """The stored history with today's bar replaced or added. Returns `stored` itself when the quote is nothing new,
    and None when it can't be placed (`_place_quote`). Those take the 5-day pull."""
    place = _place_quote(bar, stored, today)
    if place is None or place == "same":
        return stored if place else None
    keep = stored.iloc[:-1] if place == "replace" else stored
    # The one new row, made in the stored columns' own types: 0.4 ms a name against 1 ms for building it loose and
    # converting it, which was over two of a refresh's seconds across 2,037 names (2026-12-07).
    row = pd.DataFrame({c: pd.array([bar[c]], dtype=stored[c].dtype) for c in stored.columns})
    return pd.concat([keep, row], ignore_index=True)


def pull_quotes(symbols: list[str]) -> dict[str, dict]:
    """One bulk quote for these names, keyed by Yahoo's ticker, for `close_history` and `collect_quotes`."""
    return _quotes([_ticker(s) for s in symbols])


def _stored_closes(symbol: str, df: pd.DataFrame | None) -> tuple[np.ndarray, np.ndarray] | None:
    """A name's stored days and closes as arrays, oldest first, from its stored bars `df`; kept until they change."""
    if df is None or df.empty:
        return None
    hit = _close_cache.get(symbol)
    if hit and hit[0] is df:
        return hit[1], hit[2]
    days, px = df["date"].to_numpy("datetime64[D]"), df["close"].to_numpy(float)
    if len(days) > 1 and not (days[1:] > days[:-1]).all():   # out of order or a day twice: as a pivot would read it
        mean = df.groupby("date")["close"].mean().sort_index()
        days, px = mean.index.to_numpy("datetime64[D]"), mean.to_numpy(float)
    _close_cache[symbol] = (df, days, px)
    return days, px


def close_history(symbols: list[str], quotes: dict[str, dict] | None = None) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], list[str]]:
    """symbol -> (days, closes) from the stored daily bars, and with `quotes` (`pull_quotes`) today's price laid over
    them in memory, by the same rules `collect_quotes` stores it with. Nothing is written, so this is the quickest way
    to today's closes. Also returns the names whose quote was missing or couldn't be placed: they show their stored
    closes until `collect_quotes` has pulled them. Treat the arrays as read-only."""
    today = datetime.now(NY).date()
    out, unplaced = {}, []
    for s in symbols:
        stored = _read(bars_path(s))
        have = _stored_closes(s, stored)
        if quotes is None:
            if have:
                out[s] = have
            continue
        q = quotes.get(_ticker(s))
        bar = _quote_bar(s, q) if q else None
        place = _place_quote(bar, stored, today) if bar and have else None
        if place is None:
            unplaced.append(s)
        elif place != "same":
            days, px = have
            if place == "replace":
                px = px.copy()
                px[-1] = bar["close"]
            else:
                days, px = np.append(days, np.datetime64(bar["date"].date(), "D")), np.append(px, bar["close"])
            have = (days, px)
        if have:
            out[s] = have
    return out, unplaced


def collect_quotes(symbols: list[str], quotes: dict[str, dict] | None = None, pull_behind: bool = True) -> dict:
    """The dashboard's fastest stored pull: today's bar for every name from one bulk quote (`quotes` when the caller
    has already pulled it). It can't see a dividend or split re-basing past prices, so the server runs
    `collect_recent` once a day behind it and the 4:30 PM job pulls five full years. Anything the quote can't place
    goes to `collect_recent` straight away, unless `pull_behind` is off and the caller sees to the `behind` names."""
    tickers = {_ticker(s): s for s in symbols}
    quotes = _quotes(list(tickers)) if quotes is None else quotes
    today = datetime.now(NY).date()

    behind, changed = [], []
    for ticker, symbol in tickers.items():
        path = bars_path(symbol)
        stored = _read(path)
        bar = _quote_bar(symbol, quotes[ticker]) if ticker in quotes else None
        merged = _merge_quote(bar, stored, today) if bar and stored is not None and not stored.empty else None
        if merged is None:
            behind.append(symbol)
        elif merged is not stored:
            changed.append((merged, path))
    with ThreadPoolExecutor(max_workers=8) as pool:  # only the writes: the merging is faster on one thread
        list(pool.map(lambda c: _store(*c), changed))
    stats = collect_recent(behind) if behind and pull_behind else {"full": [], "failed": [], "suspect": []}
    log.info("quotes_done symbols=%d behind=%d", len(symbols), len(behind))
    return {"symbols": len(symbols), "behind": behind, "full": stats["full"], "failed": stats["failed"], "suspect": stats["suspect"]}


def collect(symbols: list[str], period: str = "5y") -> dict:
    import yfinance as yf
    failed, suspect = [], []
    probing = len(symbols) >= 10
    chunks = [symbols[:3], *(symbols[i:i + CHUNK] for i in range(3, len(symbols), CHUNK))] if probing else [
        symbols[i:i + CHUNK] for i in range(0, len(symbols), CHUNK)
    ]
    for idx, chunk in enumerate(chunks):
        tickers = {_ticker(s): s for s in chunk}
        with _yahoo:
            data = yf.download(list(tickers), period=period, interval="1d", auto_adjust=False, actions=True, group_by="ticker",
                               threads=True, timeout=15, progress=False)
        columns = set(data.columns.get_level_values(0)) if not data.empty else set()
        frames = [(symbol, _frame(symbol, data[ticker]) if ticker in columns else pd.DataFrame()) for ticker, symbol in tickers.items()]
        if probing and idx == 0 and not any(not df.empty for _, df in frames):
            log.warning("bars_aborted_offline symbols=%d", len(symbols))
            return {"symbols": len(symbols), "failed": list(symbols), "suspect": []}
        for symbol, df in frames:
            if not _save(symbol, df):
                failed.append(symbol)
            elif symbol not in INDEXES and _suspect(df):
                suspect.append(symbol)
    stats = {"symbols": len(symbols), "failed": failed, "suspect": suspect}
    log.info("bars_done %s", stats)
    return stats


def intraday_path(symbol: str) -> str:
    return f"bars_5m/symbol={symbol.replace(' ', '_')}.parquet"


def collect_intraday(symbols: list[str], days: int = 5) -> dict:
    """Pull the last `days` sessions of 5-minute regular-session bars (Yahoo keeps about 60 days) and merge them
    into each symbol's stored file. Kept so every verdict's stop can be replayed on the same 10-minute checks the
    order job makes (learn._mark_outcome). Columns: `at` (the bar's start, UTC) and `close`."""
    import yfinance as yf
    failed = []
    for i in range(0, len(symbols), CHUNK):
        chunk = symbols[i:i + CHUNK]
        tickers = {_ticker(s): s for s in chunk}
        with _yahoo:
            data = yf.download(list(tickers), period=f"{min(days, 59)}d", interval="5m", prepost=False, auto_adjust=False,
                               group_by="ticker", threads=PULL_THREADS, timeout=15, progress=False)
        for ticker, symbol in tickers.items():
            if ticker not in data.columns.get_level_values(0):
                failed.append(symbol)
                continue
            sub = data[ticker]
            close = sub["Close"].dropna()
            if close.empty:
                failed.append(symbol)
                continue
            idx = pd.DatetimeIndex(close.index)
            idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            cols: dict[str, object] = {"at": idx, "close": close.to_numpy(float)}
            for src_col, dst_col in (("Open", "open"), ("High", "high"), ("Low", "low"), ("Volume", "volume")):
                if src_col in sub.columns:
                    cols[dst_col] = sub[src_col].reindex(close.index).to_numpy(float)
            new = pd.DataFrame(cols)
            old = _read(intraday_path(symbol))
            if old is not None and not old.empty:
                new = pd.concat([old[~old["at"].isin(new["at"])], new], ignore_index=True)
            _store(new.sort_values("at").reset_index(drop=True), intraday_path(symbol))
    stats = {"symbols": len(symbols), "failed": failed}
    log.info("intraday_done symbols=%d failed=%d", len(symbols), len(failed))
    return stats


class IntradayCloses(dict):
    """symbol -> 5-minute closes indexed by each bar's start in New York time: what `load_intraday` returns, and a
    plain dict to anything that reads it as one. It also keeps each name's bar times and closes as arrays, so one
    session's bars are found by a search, not by filtering the whole series each time. The stop replay
    (paper/learn.py) asks for a session's bars several thousand times in one dashboard build."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self._arrays: dict[str, tuple[pd.Series, np.ndarray, np.ndarray, bool]] = {}

    def session(self, symbol: str, start: int, end: int) -> tuple[np.ndarray, np.ndarray] | None:
        """The name's bar times (UTC nanoseconds) and closes from `start` up to but not including `end`, in stored
        order; None when the name has no bars at all."""
        x = self.get(symbol)
        if x is None:
            return None
        hit = self._arrays.get(symbol)
        if hit is None or hit[0] is not x:
            at = x.index.as_unit("ns").asi8
            hit = self._arrays[symbol] = (x, at, x.to_numpy(), bool((at[1:] >= at[:-1]).all()))
        _, at, px, in_order = hit
        if in_order:
            lo, hi = np.searchsorted(at, start, "left"), np.searchsorted(at, end, "left")
            return at[lo:hi], px[lo:hi]
        keep = (at >= start) & (at < end)
        return at[keep], px[keep]


def load_intraday(symbols: list[str]) -> IntradayCloses:
    """symbol -> stored 5-minute closes, indexed by each bar's start in New York time."""
    out = IntradayCloses()
    for s in symbols:
        df = _read(intraday_path(s))
        if df is not None and not df.empty:
            out[s] = pd.Series(df["close"].to_numpy(float), index=pd.DatetimeIndex(df["at"]).tz_convert(NY))
    return out


def load_intraday_frame(symbols: list[str]) -> dict[str, pd.DataFrame]:
    """symbol -> stored 5-minute DataFrame (at least `close`, plus `open`/`high`/`low`/`volume` when present), NY-indexed."""
    out: dict[str, pd.DataFrame] = {}
    for s in symbols:
        df = _read(intraday_path(s))
        if df is not None and not df.empty:
            f = df.copy()
            f.index = pd.DatetimeIndex(f["at"]).tz_convert(NY)
            out[s] = f.drop(columns=["at"]).sort_index()
    return out


def intraday_closes(symbols: list[str], sessions: int = 5) -> dict[str, pd.Series]:
    """Closes of the last `sessions` sessions' 15-minute regular-session bars from Yahoo, indexed by each bar's
    start in New York time. Nothing is stored."""
    import yfinance as yf
    tickers = {_ticker(s): s for s in symbols}
    with _yahoo:
        data = yf.download(list(tickers), period=f"{sessions}d", interval="15m", prepost=False, auto_adjust=False,
                           group_by="ticker", threads=PULL_THREADS, timeout=15, progress=False)
    out = {}
    for ticker, symbol in tickers.items():
        if ticker not in data.columns.get_level_values(0):
            continue
        close = data[ticker]["Close"].dropna()
        if close.empty:
            continue
        idx = pd.DatetimeIndex(close.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx
        out[symbol] = pd.Series(close.to_numpy(float), index=idx.tz_convert(NY)).sort_index()
    return out
