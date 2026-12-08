"""Rows for the dashboard's "Tonight's market" section, from the night's brief and our stored data.

One JSON array; each row has a `section` saying what it is:
  meta        one row: as_of and when the brief was built
  factor      one row per factor pair: returns, z-scores and RSI
  regime      the last 60 sessions: breadth, sector correlation, SPY realized vol, VIX, VIX3M, 10y yield
  calendar    expiries and period ends, in sessions from tonight
  leveraged   leveraged ETF rebalance per 1% move, by index
  volctl      one row: vol-control exposure and how a move tomorrow would change it
  trend       one row per asset: trend score and the nearest flip level
  basket      one row per themed basket in journal/reference/baskets.json: today's snapshot against its
              hedge, and from daily bars, when every member has them, the basket-vs-hedge spread's 5- and
              20-day moves and z-score
  basket_member  one row per member: why it belongs, liquidity, today's move, 5- and 20-day moves
  earnings    one row per report in the next 10 sessions or the last 5: dates from Yahoo Finance, the price
              reaction from our daily bars
"""

import json
import logging
from concurrent.futures import Future
from datetime import date, datetime

import numpy as np
import pandas as pd

from . import earnings, journal, storage
from .bars import bars_path, close_history, load
from .config import NY
from .universe import INDEXES, SECTORS, idea_universe

WORKER_WAIT = 30  # seconds before a stuck worker's calculation is redone in the server
REGIME_SESSIONS = 60


def _num(x, digits: int = 4):
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return round(v, digits) if np.isfinite(v) else None


def _brief(as_of: date) -> dict:
    path = journal.JOURNAL / "briefs" / f"{as_of}.json"
    if not path.exists():
        raise FileNotFoundError(f"no brief for {as_of}; build it with fr brief --as-of {as_of}")
    return json.loads(path.read_text())


def _factors(brief: dict) -> list[dict]:
    rows = []
    for p in brief.get("factor_pairs", []):
        rows.append({"section": "factor", "pair": p["pair"], "long": p["long"], "short": p["short"],
                     "ret_1d": _num(p["ret_1d"]), "ret_5d": _num(p["ret_5d"]), "ret_20d": _num(p["ret_20d"]),
                     "z_50d": _num(p["z_50d"], 2), "z_200d": _num(p["z_200d"], 2), "rsi14": _num(p["rsi14"], 1)})
    return rows


def _regime(as_of: date) -> list[dict]:
    bars = load(idea_universe())
    if bars.empty or "date" not in bars.columns:
        return []
    bars = bars[bars["date"].dt.date <= as_of]
    if bars.empty:
        return []
    close = bars.pivot_table(index="date", columns="symbol", values="close").sort_index()
    above = (close > close.rolling(50).mean()).where(close.rolling(50).count() >= 50)
    breadth = above.mean(axis=1)
    sectors = close[[s for s in SECTORS if s in close]].pct_change()
    idx = close.index[-REGIME_SESSIONS:]
    corr = {}
    for d in idx:
        window = sectors.loc[:d].tail(20).corr().to_numpy()
        corr[d] = window[np.triu_indices_from(window, k=1)].mean()
    rv = np.log(close["SPY"]).diff().rolling(20).std() * np.sqrt(252)
    index_close = load(list(INDEXES))
    index_close = index_close.pivot_table(index="date", columns="symbol", values="close") if not index_close.empty \
        else pd.DataFrame()
    rows = []
    for d in idx:
        tnx = index_close.at[d, "TNX"] if "TNX" in index_close and d in index_close.index else None
        vix = index_close.at[d, "VIX"] if "VIX" in index_close and d in index_close.index else None
        vix3m = index_close.at[d, "VIX3M"] if "VIX3M" in index_close and d in index_close.index else None
        px = {s: _num(close.at[d, s], 2) if s in close and d in close.index else None for s in ("SPY", "QQQ", "IWM")}
        rows.append({"section": "regime", "date": d.strftime("%Y-%m-%d"), "pct_above_50": _num(breadth.get(d)),
                     "sector_corr_20d": _num(corr[d]), "spy_rv20": _num(rv.get(d)), "vix": _num(vix, 2),
                     "vix3m": _num(vix3m, 2), "ten_year": _num(tnx / 10 if tnx is not None else None, 3),
                     "spy": px["SPY"], "qqq": px["QQQ"], "iwm": px["IWM"]})
    return rows


def _flows(brief: dict) -> list[dict]:
    ff = brief.get("forced_flows") or {}
    rows = []
    for key, e in (ff.get("calendar") or {}).items():
        if isinstance(e, dict):
            rows.append({"section": "calendar", "event": key, "date": e["date"], "sessions_away": e.get("sessions_away")})
    lev = ff.get("leveraged_etfs") or {}
    for g in lev.get("groups", []):
        rows.append({"section": "leveraged", "exposure": g["exposure"], "reference": g["reference"],
                     "rebalance_per_1pct": g["rebalance_per_1pct"], "rebalance_today": g["rebalance_today"],
                     "per_1pct_vs_reference_adv": g["per_1pct_vs_reference_adv"],
                     "net_assets_age_days": lev.get("net_assets_age_days")})
    vc = ff.get("vol_control") or {}
    if "exposure" in vc:
        s = vc.get("exposure_change_if_spy_moves", {})
        rows.append({"section": "volctl", "exposure": vc["exposure"], "exposure_change_1d": vc["exposure_change_1d"],
                     "exposure_change_5d": vc["exposure_change_5d"], "exposure_percentile_5y": vc["exposure_percentile_5y"],
                     "ewma_vol": vc["ewma_vol"], "if_down_3": s.get("-3%"), "if_down_2": s.get("-2%"),
                     "if_down_1": s.get("-1%"), "if_up_1": s.get("+1%"), "if_up_2": s.get("+2%")})
    for t in ff.get("trend", []):
        n = t["nearest_flip"]
        rows.append({"section": "trend", "symbol": t["symbol"], "close": t["close"], "score": t["score"],
                     "flip_days": n["days"], "flip_price": n["flip_price"], "flip_distance_atr": n["flip_distance_atr"]})
    return rows


BASKETS = journal.JOURNAL / "reference" / "baskets.json"


def basket_library() -> dict:
    p = BASKETS if BASKETS.exists() else journal.ref_path("baskets.json")
    return json.loads(p.read_text()) if p.exists() else {"baskets": []}


def _day_move(closes: np.ndarray, stored: float | None) -> float | None:
    """The latest session's move in percent from daily closes, or the stored snapshot before bars exist."""
    return (closes[-1] / closes[-2] - 1) * 100 if len(closes) > 1 else stored


def _baskets(history: dict | None = None, snapshot_at: datetime | None = None) -> list[dict]:
    """The basket watchlist. Daily-bar stats need every member's bars; until `fr bars` has pulled a name, its
    basket shows only the snapshot and says how many names are waiting.

    `history` is `bars.close_history` for the baskets' names, given by the baskets-only refresh with today's quotes
    laid over the stored bars and `snapshot_at` as the time of those quotes; without it the stored bars are read.
    Every name's closes go into one table once, and each basket takes its columns from it."""
    lib = basket_library()
    if history is None:
        history = close_history(sorted({s for b in lib["baskets"] for s in [b["hedge"], *(m["symbol"] for m in b["members"])]}))[0]
    names = [s for s, (days, _) in history.items() if len(days)]
    col = {s: i for i, s in enumerate(names)}
    all_days = np.unique(np.concatenate([history[s][0] for s in names])) if names else np.array([], "datetime64[D]")
    table = np.full((len(all_days), len(names)), np.nan)
    for s, i in col.items():
        days, px = history[s]
        table[np.searchsorted(all_days, days), i] = px
    index = pd.DatetimeIndex(all_days)
    own: dict[str, tuple[np.ndarray, pd.Timestamp | None]] = {}   # a name's own closes and its last day, worked out once

    def closes_of(s: str) -> tuple[np.ndarray, pd.Timestamp | None]:
        if s not in own:
            if s in col:
                px = table[:, col[s]]
                there = np.flatnonzero(~np.isnan(px))
                own[s] = (px[there], index[there[-1]] if len(there) else None)
            else:
                own[s] = (np.array([]), None)
        return own[s]

    rows = []
    for b in lib["baskets"]:
        symbols = [m["symbol"] for m in b["members"]]
        mine = [s for s in dict.fromkeys([*symbols, b["hedge"]]) if s in col]
        part = table[:, [col[s] for s in mine]]
        traded = ~np.isnan(part).all(axis=1)   # the days at least one of this basket's names has a close
        closes = pd.DataFrame(part[traded], index=index[traded], columns=mine) if mine else pd.DataFrame()
        have = [s for s in symbols if s in closes.columns]
        member_rows = []
        for m in b["members"]:
            s = m["symbol"]
            c, last = closes_of(s)
            member_rows.append({
                "section": "basket_member", "basket": b["id"], "symbol": s, "why": m.get("why", ""),
                "avg_usd_volume_90d": m.get("avg_usd_volume_90d"), "change_pct": _num(_day_move(c, m.get("change_pct")), 2),
                "ret_5d": _num(c[-1] / c[-6] - 1) if len(c) > 5 else None,
                "ret_20d": _num(c[-1] / c[-21] - 1) if len(c) > 20 else None,
                "bars_through": last.date().isoformat() if len(c) else None,
            })
        moves = [r["change_pct"] for r in member_rows if r["change_pct"] is not None]
        basket_today = sum(moves) / len(moves) if len(moves) == len(symbols) else None
        hedge_today = _day_move(closes_of(b["hedge"])[0], b.get("hedge_change_pct"))
        pulled = snapshot_at or storage.modified(bars_path(b["hedge"]))
        row = {
            "section": "basket", "id": b["id"], "name": b["name"], "hedge": b["hedge"], "story": b.get("story", ""),
            "watch": b.get("watch", ""), "caution": b.get("caution", ""), "source": b.get("source", ""),
            "members": ", ".join(symbols), "n_members": len(symbols), "missing_bars": len(symbols) - len(have),
            "snapshot_at": pulled.astimezone(NY).isoformat() if pulled else lib.get("snapshot_at"),
            "today_pct": _num(basket_today, 2), "hedge_today_pct": _num(hedge_today, 2),
            "spread_today_pct": _num(basket_today - hedge_today, 2) if basket_today is not None and hedge_today is not None else None,
            "ret_5d": None, "ret_20d": None, "z_50d": None, "bars_through": None,
        }
        if not have or b["hedge"] not in closes.columns or len(have) < len(symbols):
            rows += [row, *member_rows]
            continue
        # Equal weight, rebalanced daily: the basket's daily return is its members' average.
        rets = closes.pct_change()
        spread = (rets[symbols].mean(axis=1, skipna=False) - rets[b["hedge"]]).dropna()
        idx = (1 + spread).cumprod()
        if len(idx) > 50:
            w = idx.iloc[-50:]
            row.update(ret_5d=_num(idx.iloc[-1] / idx.iloc[-6] - 1), ret_20d=_num(idx.iloc[-1] / idx.iloc[-21] - 1),
                       z_50d=_num((idx.iloc[-1] - w.mean()) / w.std(), 2), bars_through=idx.index[-1].date().isoformat())
        rows += [row, *member_rows]
    return rows


def _reaction(symbol: str, hedge: str, report: date, session: str) -> dict:
    """The first session that traded on the report: its gap and move, alone and against the hedge."""
    bars = load([symbol, hedge])
    if bars.empty or symbol not in set(bars["symbol"]):
        return {}
    px = {s: g.assign(date=pd.to_datetime(g["date"])).set_index("date").sort_index() for s, g in bars.groupby("symbol")}
    d = px[symbol]
    after = d.index[d.index > pd.Timestamp(report)] if session == "after_close" else d.index[d.index >= pd.Timestamp(report)]
    if not len(after) or d.index.get_loc(after[0]) == 0:
        return {}
    t = after[0]
    prev = d["close"].iloc[d.index.get_loc(t) - 1]
    day = d.at[t, "close"] / prev - 1
    out = {"reaction_date": t.date().isoformat(), "gap_pct": _num((d.at[t, "open"] / prev - 1) * 100, 2), "day_pct": _num(day * 100, 2)}
    if hedge in px and t in px[hedge].index:
        c = px[hedge]["close"]
        out["vs_hedge_pct"] = _num((day - (c.at[t] / c.iloc[c.index.get_loc(t) - 1] - 1)) * 100, 2)
    return out


def _earnings(as_of: date) -> list[dict]:
    lib = earnings.load()
    member_of: dict[str, list[dict]] = {}
    for b in basket_library()["baskets"]:
        for m in b["members"]:
            member_of.setdefault(m["symbol"], []).append(b)
    sessions = [d.date() for d in journal._calendar().valid_days(as_of - pd.Timedelta(days=12), as_of + pd.Timedelta(days=25))]
    i = sessions.index(as_of)
    window_end, recent_start = sessions[min(i + 10, len(sessions) - 1)], sessions[max(i - 4, 0)]
    from .paper import book

    legs = {leg["symbol"] for t in book.trades() if t["state"] != "closed" for leg in t["legs"]} if book.ROOT.exists() else set()
    rows = []
    for symbol, reports in lib.get("names", {}).items():
        groups = member_of.get(symbol, [])
        hedge = groups[0]["hedge"] if groups else "SPY"
        for r in reports:
            d = date.fromisoformat(r["date"])
            # A report tonight hasn't traded yet, so it stays upcoming until a session has reacted to it.
            done = d < as_of or (d == as_of and r["session"] != "after_close")
            if not recent_start <= d <= window_end:
                continue
            row = {"section": "earnings", "kind": "recent" if done else "upcoming", "symbol": symbol, "date": r["date"],
                   "when": r["session"], "baskets": ", ".join(b["name"] for b in groups), "hedge": hedge,
                   "eps_estimate": r.get("eps_estimate"), "eps_reported": r.get("eps_reported"),
                   "surprise_pct": r.get("surprise_pct"), "held_leg": symbol in legs,
                   "sessions_away": sum(1 for s in sessions if as_of < s <= d), "tonight": d == as_of,
                   "pulled_at": lib.get("pulled_at")}
            rows.append(row | _reaction(symbol, hedge, d, r["session"]) if done else row)
    return sorted(rows, key=lambda r: (r["date"], r["symbol"]))


def _live_pairs(brief: dict, as_of: date) -> dict:
    """The factor board from the latest bars, when a refresh has brought bars newer than the brief."""
    bars = load(idea_universe())
    if bars.empty or bars["date"].max().date() <= as_of:
        return brief
    return {"factor_pairs": journal._records(journal.factor_pair_technicals(bars))}


def _latest_session() -> date:
    today = datetime.now(NY).date()
    return journal._calendar().valid_days(today - pd.Timedelta(days=10), today)[-1].date()


def _saved_dates(folder: str) -> list[date]:
    return sorted(date.fromisoformat(p.stem) for p in (journal.JOURNAL / folder).glob("*.json"))


def _newest_bar() -> date | None:
    spy = load(["SPY"])
    return None if spy.empty else spy["date"].max().date()


def _routine() -> list[dict]:
    """The daily routine and whether each step ran; a failure here never costs the rest of the page."""
    try:
        from . import routine

        return routine.rows()
    except Exception as e:
        logging.getLogger(__name__).warning("routine_rows_failed error=%r", e)
        return []


def _portfolio() -> list[dict]:
    """Both books as one portfolio; a failure here never costs the rest of the page."""
    try:
        from . import portfolio

        return portfolio.rows()
    except Exception as e:
        logging.getLogger(__name__).warning("portfolio_rows_failed error=%r", e)
        return []


def _unsaved_brief(day: date) -> dict:
    return journal.build_brief(day, write=False)


def _live_screen() -> dict:
    from . import screen

    return screen.build()


def _start(workers, fn, *args) -> Future | None:
    """Starts `fn` in a worker process, the only way these two heavy calculations can overlap under Python."""
    try:
        return workers.submit(fn, *args) if workers else None
    except Exception as e:
        logging.getLogger(__name__).warning("worker_start_failed error=%r", e)
        return None


def _finish(job: Future | None, fn, *args):
    """The worker's result, or the same calculation done here if there is no worker or it failed."""
    if job is not None:
        try:
            return job.result(timeout=WORKER_WAIT)
        except Exception as e:
            logging.getLogger(__name__).warning("worker_failed error=%r", e)
    return fn(*args)


def _screen_is_stale(newest: date | None) -> bool:
    saved = _saved_dates("screens")
    return newest is not None and (not saved or newest > saved[-1])


def build(as_of: date | None = None, workers=None) -> list[dict]:
    """The dashboard's rows. With no date they come from the latest stored bars: when those are newer than the last
    saved brief or screen, an unsaved version is built from them and nothing is written. A date reads that night's
    saved brief. `workers` is a process pool that takes the unsaved brief and screen, if the caller has one."""
    from .paper import book

    newest, briefs = _newest_bar(), _saved_dates("briefs")
    live = as_of is None and newest is not None and (not briefs or newest > briefs[-1])
    as_of = newest if live else (as_of or briefs[-1])
    started = _restart()
    pass_screen = _pass_screen() if started else []
    brief_job = _start(workers, _unsaved_brief, as_of) if live else None
    screen_job = _start(workers, _live_screen) if not pass_screen and _screen_is_stale(newest) else None
    rows_first = [*_regime(as_of), *_baskets(), *_earnings(_latest_session()), *_paper()]
    brief = _finish(brief_job, _unsaved_brief, as_of) if live else _brief(as_of)
    meta = {"section": "meta", "as_of": brief["as_of"], "built_at": brief["built_at"],
            "bars_through": brief.get("bars_through"),
            "next_session": journal.next_trading_day(as_of).isoformat(), **book.marks_info()}
    if started:   # the restarted book: one swing book, three passes a day (journal/paper/book.json)
        meta |= {"design": started.get("design"), "book_started": started.get("started"), "book_capital": started.get("capital")}
    pairs = _live_pairs(brief, as_of)
    meta["factor_live"] = pairs is not brief
    screen_rows = pass_screen or _screen(newest, screen_job)
    return [meta, *_factors(pairs), *_flows(brief), *screen_rows, *rows_first, *_routine(), *_portfolio()]


def _restart() -> dict | None:
    from . import portfolio

    return portfolio.restart()


def _pass_screen() -> list[dict]:
    """The restarted book's shortlist: the newest live screen a pass was given, as saved."""
    found = [json.loads(p.read_text()) for p in sorted((journal.JOURNAL / "screens" / "live").glob("*.json"))
             if not p.stem.endswith("-overnight")][-6:]   # the overnight sweep's quotes sit beside the screens
    if not found:
        return []
    s = max(found, key=lambda x: x["built_at"])
    return [{"section": "screen", "rank": i, "as_of": s["as_of"], "built_at": s["built_at"], "live": False, "name": c["name"],
             "kind": c["kind"], "setup": c["setup"], "direction": c["direction"], "score": c["score"], "why": c["why"],
             "chart": c["chart"], "hedge": c.get("hedge"), "basket_id": c.get("basket_id"),
             "slot": s.get("slot"), "session": s.get("session"), "prices_at": s.get("prices_at")}
            for i, c in enumerate(s["candidates"], 1)]


def _screen(newest: date | None = None, job: Future | None = None) -> list[dict]:
    """The latest screen's shortlist, one row per candidate. When stored bars are newer than the last saved screen
    it is rebuilt from them for display and not saved; the research passes read only the saved one."""
    if _restart() and (rows := _pass_screen()):
        return rows
    paths = sorted((journal.JOURNAL / "screens").glob("*.json"))
    s, live = None, False
    if _screen_is_stale(newest):
        try:
            s, live = _finish(job, _live_screen), True
        except Exception as e:
            logging.getLogger(__name__).warning("live_screen_failed error=%r", e)
    if s is None:
        if not paths:
            return []
        s = json.loads(paths[-1].read_text())
    return [{"section": "screen", "rank": i, "as_of": s["as_of"], "built_at": s["built_at"], "live": live, "name": c["name"],
             "kind": c["kind"], "setup": c["setup"], "direction": c["direction"], "score": c["score"], "why": c["why"],
             "chart": c["chart"], "hedge": c.get("hedge"), "basket_id": c.get("basket_id")}
            for i, c in enumerate(s["candidates"], 1)]


def _paper() -> list[dict]:
    """Every paper trade (`fr paper`), one row each, plus the account's latest value."""
    from .paper import book

    if not book.ROOT.exists():
        return []
    from .paper import learn

    rows = [{"section": "paper", **r} for r in book.rows()]
    try:  # the verdicts need bars for every proposal's legs; the trades are still worth showing without them
        verdicts = learn.outcomes()
        rows += [{"section": "paper_proposal", **r} for r in verdicts]
        rows.append({"section": "paper_rank", **learn.rank_table(verdicts)})
        rows += [{"section": "paper_planned", **r} for r in learn.as_planned_history(verdicts)]
    except Exception as e:
        logging.getLogger(__name__).warning("paper_proposals_failed error=%r", e)
        verdicts = None
    if verdicts is not None:
        try:  # the pre-registered main test (learn.main_test): the page's headline answer to takes vs passes
            rows.append({"section": "paper_test", **learn.main_test(verdicts)})
        except Exception as e:
            logging.getLogger(__name__).warning("paper_test_failed error=%r", e)
    if not any(r["section"] == "paper" for r in rows) and not _restart():
        return rows
    fills = sorted((book.ROOT / "fills").glob("*.json"))
    last = json.loads(fills[-1].read_text()) if fills else {}
    today = datetime.now(NY).date()
    ahead = journal.sessions_from(today, 6)
    rows.append({"section": "paper_account", "session": last.get("session"), "pulled_at": last.get("pulled_at"),
                 "net_liquidation": last.get("net_liquidation"), "positions": len(last.get("positions") or {}),
                 "mismatches": book.reconcile(last["positions"]) if last.get("positions") is not None else [],
                 "halted": book.HALT.read_text().strip() if book.HALT.exists() else None, "alerts": book.alerts(),
                 "paused": [p.read_text().strip() for p in sorted(book.ROOT.glob("PAUSE-*"))],
                 "sessions_ahead": [d.isoformat() for d in ahead],
                 "half_days": [d.isoformat() for d in ahead if journal.is_half_day(d)], **book.marks_info()})
    return rows
