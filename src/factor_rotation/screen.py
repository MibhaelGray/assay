"""The candidate screen entrypoint and shared screening primitives.

`build()` (nightly, settled daily bars) and `build_live(slot)` (for night/morning/midday passes on live prices)
delegate to the v8 two-channel screener (`screen_v8.py`). Shared feature extraction, hedge fitting, overnight
quote/sweep checking, re-judge checks, and screen file I/O live here.
"""

import json
import re
import time
from datetime import date, datetime

import numpy as np
import pandas as pd

from . import bars, earnings, edgar, journal, live
from .analytics.technicals import atr, rsi
from .config import NY
from .market import _regime, basket_library
from .universe import BARS_ONLY, BROAD, ETFS, INDUSTRIES, SECTORS, screen_universe

MIN_DOLLAR_VOLUME = 15e6
OVERNIGHT_CLIENT = 93   # the night screen's spread check: its own gateway connection, apart from the order job's
SWEEP_CLIENT = 94       # the overnight sweep's own gateway connection
OVERNIGHT_MOVE_ATR = 1.5
MIN_OVERNIGHT_DOLLARS = 25_000
GATEWAY_RETRY_WAIT = 10  # seconds before the night screen asks the gateway a second time
HEDGES_SHOWN = 30       # funds trading overnight that the night screen lists for the judge to hedge with
TOP = 25
MORE = 15
# Diagnostic setup weights used by `_score`.
WEIGHTS = {
    "edgar_8k": 3.1, "edgar_13d": 3.1, "edgar_late_filing": 3.1, "edgar_insider_buy": 2.9, "edgar_6k": 3.0,
    "edgar_8k_catalyst": 2.95,
    "earnings_gap_held": 3.0, "earnings_gap_faded": 2.6, "earnings_report": 2.55,
    "relative_strength": 2.5, "relative_weakness": 2.5,
    "peer_readthrough": 2.35,
    "basket_breakout": 2.2, "basket_breakdown": 2.2, "breakout": 2.1, "breakdown": 2.1, "turn": 2.0,
    "reclaim_200": 2.0, "lost_200": 2.0, "basket_big_move": 1.8, "factor_turn": 1.6,
    "stretched": 1.0, "basket_stretched": 1.0, "factor_stretched": 1.0, "live_move": 2.4, "overnight_move": 2.4,
    "tape_shock": 2.5,
}
REJUDGE_ATR = 1.5
REJUDGE_SESSIONS = 3
# Live / overnight thematic basket context checks (`_live_basket_hit`):
LIVE_BASKET_MIN_MEMBERS = 3
LIVE_BASKET_MIN_SHARE = 0.5
LIVE_BASKET_MIN_SD = 1.5
LIVE_BASKET_MIN_AVG_MOVE = 0.015
LIVE_BASKET_MIN_OVN_DOLLARS = 250_000
LIVE_BASKET_BREADTH = 0.7
SLOTS = ("night", "late", "late2", "late3", "late4", "morning", "midday")   # proposals.NEW_PASSES
EDGAR_SETUPS = {"edgar_8k", "edgar_8k_catalyst", "edgar_13d", "edgar_late_filing", "edgar_insider_buy", "edgar_6k"}
EARNINGS_SETUPS = {"earnings_gap_held", "earnings_gap_faded", "earnings_report"}
STRETCHED_SETUPS = {"stretched", "basket_stretched", "factor_stretched"}


def route_of(setup: str, kind: str = "stock") -> tuple[str, str]:
    """(door, route) for a candidate or proposal: Door 1 ('disclosure') vs Door 2 ('market_move')."""
    if kind == "own":
        return "own", "own"
    if setup in EDGAR_SETUPS:
        return "disclosure", "edgar_filing"
    if setup in EARNINGS_SETUPS:
        return "disclosure", "earnings"
    if setup == "peer_readthrough":
        return "disclosure", "peer_readthrough"
    if setup in STRETCHED_SETUPS:
        return "market_move", "chart_control"
    if kind in ("etf", "basket", "factor"):
        return "market_move", "macro_etf_shock"
    return "market_move", "volume_shock"


TIGHT_BASE = 0.75
RECENT_EXIT = 3
MIN_HEDGE_CORR = 0.4
KEEP_BASKET_WITHIN = 0.05
HEDGE_FUNDS = [*BROAD, *SECTORS, *(f for f in INDUSTRIES if f != "ARKK")]


def _fit(a: pd.Series, b: pd.Series) -> dict | None:
    """Correlation and beta of a's daily returns on b's, or None with under 30 sessions in common."""
    x, y = a.to_numpy(float), b.to_numpy(float)  # a screen makes thousands of these; pandas took over half its time
    both = ~(np.isnan(x) | np.isnan(y))
    if both.sum() < 30:
        return None
    x, y = x[both] - x[both].mean(), y[both] - y[both].mean()
    xx, yy, xy = float(x @ x), float(y @ y), float(x @ y)
    if not xx or not yy:
        return None
    return {"corr_60d": round(xy / (xx * yy) ** 0.5, 2), "beta_60d": round(xy / yy, 2)}


def _pick_hedge(sym: str, r60: pd.DataFrame, basket_hedge: str | None, *,
                default_hedge: str | None = None, min_corr: float | None = None) -> tuple[str, dict | None]:
    """(hedge, how well it fits) for one name from its last 60 sessions of returns."""
    from . import profiles

    prof = profiles.active()
    fallback = default_hedge or prof.default_hedge
    floor = MIN_HEDGE_CORR if min_corr is None else min_corr
    if sym == "SPY":
        return "SPY", None
    if sym in ETFS:
        fit = _fit(r60[sym], r60["SPY"])
        if fit:
            fit = {**fit, "chosen": "a fund is set against the market", "weak": fit["corr_60d"] < floor}
        return "SPY", fit
    fits = {f: fit for f in {*HEDGE_FUNDS, *([basket_hedge] if basket_hedge else [])}
            if f in r60 and (fit := _fit(r60[sym], r60[f]))}
    if not fits:
        return basket_hedge or fallback, None
    best = max(sorted(fits), key=lambda f: fits[f]["corr_60d"])
    if basket_hedge in fits and fits[basket_hedge]["corr_60d"] >= fits[best]["corr_60d"] - KEEP_BASKET_WITHIN \
            and fits[basket_hedge]["corr_60d"] >= floor:
        return basket_hedge, {**fits[basket_hedge], "chosen": "its basket's hedge", "weak": False}
    if fits[best]["corr_60d"] >= floor:
        return best, {**fits[best], "chosen": f"the best match of {len(fits)} funds", "weak": False}
    fb_fit = fits.get(fallback) or fits.get("SPY") or {"corr_60d": None, "beta_60d": None}
    return fallback, {**fb_fit, "chosen": f"no fund moves with it (best {best} {fits[best]['corr_60d']:+.2f}); {fallback} by default", "weak": True}


def _fit_text(hedge: str, fit: dict | None) -> str | None:
    if not fit or fit["corr_60d"] is None:
        return None
    text = f"hedge {hedge}: correlation {fit['corr_60d']:+.2f}, beta {fit['beta_60d']:.2f}"
    return text + ("; it barely moves with the hedge, so this is close to an outright position" if fit["weak"] else "")


def _book_names(sessions: list[date], as_of: date) -> dict[str, str]:
    """Names the paper book holds, or closed within the last RECENT_EXIT sessions, and why each is left out."""
    from .paper import book, rules

    if not book.ROOT.exists():
        return {}
    recent = {d.isoformat() for d in [d for d in sessions if d <= as_of][-RECENT_EXIT:]}
    out = {}
    for t in book.trades():
        if t["state"] == "unfilled" or book.book_of(t) != book.MAIN:   # the retired small book's trades are history
            continue
        if t["state"] != "closed":
            why = f"the book holds it ({t['id']})"
        elif (t.get("exit") or {}).get("session") in recent:
            why = f"the book closed it on {t['exit']['session']} ({t['id']}: {t['exit']['reason']})"
        else:
            continue
        for sym in rules.core_symbols(t):
            out[sym] = why
    return out


def _trading_days_back(session: date, n: int) -> date:
    """The trading session `n` sessions before `session` (0 returns `session` itself)."""
    if n <= 0:
        return session
    days = [d.date() for d in journal._calendar().valid_days(session - pd.Timedelta(days=n * 3 + 10), session)]
    earlier = [d for d in days if d < session]
    return earlier[-n] if len(earlier) >= n else (earlier[0] if earlier else session)


# The filing a link points to: the 18-digit accession number in an SEC archive address. One filing has one number
# whatever document inside it the link names, so two passes that saw the same filing agree on it.
_ACCESSION = re.compile(r"/Archives/edgar/data/\d+/(\d{18})(?:/|$)")


def _filings(links: list[str] | None) -> set[str]:
    """Accession numbers of the SEC filings among a candidate's (or a verdict's) primary links."""
    return {m.group(1) for u in links or [] if (m := _ACCESSION.search(u))}


def _was(p: dict) -> dict:
    """What a recorded verdict leaves for the re-judge check: when it was, what it decided, the price it saw and
    the filings it had in front of it."""
    sig = p.get("signal") or {}
    n = sig.get("numbers") or {}
    return {"id": p.get("id"), "session": p["session"], "pass": p.get("pass"), "decision": p["decision"], "setup": p["setup"],
            "direction": p["direction"], "price": n.get("overnight_price") or n.get("price") or n.get("close"),
            "atr_pct": n.get("atr_pct"), "recorded": (p.get("recorded_at") or "")[:10],
            "filings": sorted(_filings(sig.get("primary_links")))}


def _judged(session: date) -> dict[str, dict]:
    """name -> the latest verdict a pass gave it within the last REJUDGE_SESSIONS sessions up to `session`."""
    from .paper import proposals

    if not (proposals.root() / "proposals").exists():
        return {}
    since = _trading_days_back(session, REJUDGE_SESSIONS - 1).isoformat()
    out = {}
    for p in proposals.every():
        if p.get("reviewed") and since <= p["session"] <= session.isoformat():
            out[p["name"]] = _was(p)
    return out


def _judged_already(c: dict, was: dict) -> str | None:
    """Why this candidate isn't judged again, or None if a new filing arrived or it has moved enough since."""
    said = f"the {was['pass'] or 'last'} pass for {was['session']} judged it ({was['decision']})"
    # Re-admit on a filing the earlier verdict did not have in front of it. Filings are matched by accession number,
    # not by date: until 2026-11-30 a filing dated the same day as the earlier verdict's session counted as new, so
    # a morning verdict on a Form 6-K came back at midday on the same filing (four names that day).
    if c["setup"] in EDGAR_SETUPS:
        now = _filings(c.get("primary_links"))
        if now - set(was.get("filings") or ()):
            return None
        if not now:   # no link names the filing (EDGAR gave no accession number): go by its date
            filed = c.get("filed") or ""
            if was["setup"] not in EDGAR_SETUPS or (filed and filed > (was.get("recorded") or was["session"])):
                return None
    nums = c.get("numbers") or {}
    now = nums.get("overnight_price") or nums.get("price")
    if c["kind"] in ("stock", "etf") and now and was.get("price") and was.get("atr_pct"):
        moved = (now / was["price"] - 1) / was["atr_pct"]
        return None if abs(moved) >= REJUDGE_ATR else f"{said} and it has moved {moved:+.1f} ATR since, under {REJUDGE_ATR:g}"
    if (c["setup"], c["direction"]) != (was["setup"], was["direction"]):
        return None
    return f"{said} on the same setup"


def _prev_hit_keys(session: date | None = None, slot: str | None = None) -> set[tuple[str, str, str]]:
    """(name, setup, direction) triples from the most recent saved hits file strictly before (session, slot)."""
    import gzip

    folder = journal.JOURNAL / "screens" / "hits"
    if not folder.exists():
        return set()
    order = {s: i for i, s in enumerate(SLOTS)}
    cur = (session.isoformat(), order.get(slot or "", 9)) if session else None
    best_key, best_path = None, None
    for path in folder.glob("*.json.gz"):
        stem = path.name[:-len(".json.gz")]
        parts = stem.rsplit("-", 1)
        if len(parts) != 2:
            continue
        k = (parts[0], order.get(parts[1], 9))
        if cur is not None and k >= cur:
            continue
        if best_key is None or k > best_key:
            best_key, best_path = k, path
    if best_path is None:
        return set()
    try:
        with gzip.open(best_path, "rt") as fh:
            doc = json.load(fh)
        return {(h["name"], h["setup"], h["direction"]) for h in doc.get("hits") or []}
    except (OSError, ValueError, EOFError):
        return set()


def _score(hit: dict) -> float:
    return WEIGHTS[hit["setup"]] + min(hit["strength"], 6) / 6 + sum((hit.get("adjust") or {}).values())


def _pct(x: float, places: int = 1) -> str:
    return f"{x * 100:+.{places}f}%"


def _groups() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for b in basket_library()["baskets"]:
        for m in b["members"]:
            out.setdefault(m["symbol"], []).append(b)
    return out


class _Days:
    """Trading-session arithmetic around tonight."""

    def __init__(self, as_of: date):
        # One calendar lookup up front: building the exchange calendar per report is slow.
        self.as_of = as_of
        cal = journal._calendar().valid_days(as_of - pd.Timedelta(days=800), as_of + pd.Timedelta(days=90))
        self.sessions = [d.date() for d in cal]
        self.open = set(self.sessions)
        self.next = next(d for d in self.sessions if d > as_of)
        self.ahead = [d for d in self.sessions if d >= self.next]

    def reaction(self, report: dict) -> date | None:
        """The first session that trades on a report."""
        d = date.fromisoformat(report["date"])
        if report["session"] == "after_close":
            return next((s for s in self.sessions if s > d), None)
        return d if report["session"] == "before_open" and d in self.open else None

    def sessions_away(self, d: date) -> int | None:
        """1 = the next session."""
        return self.ahead.index(d) + 1 if d in self.ahead else None


def _next_report(symbol: str, reports: dict, days: _Days) -> dict | None:
    best = None
    for r in reports.get(symbol, []):
        d = days.reaction(r)
        if d and d > days.as_of and (best is None or d < best["reacts"]):
            best = {"date": r["date"], "when": r["session"], "reacts": d, "sessions_away": days.sessions_away(d)}
    return best


def _verdict(f: dict) -> tuple[str, dict]:
    """One line on the chart, and the numbers behind it."""
    c = f["close"]
    if f["sma200"] is None:
        trend = "above the 50-day; under 200 days of history" if c > f["sma50"] else "below the 50-day; under 200 days of history"
    elif c > f["sma50"] and c > f["sma200"]:
        trend = "above the 50 and 200-day"
    elif c < f["sma50"] and c < f["sma200"]:
        trend = "below the 50 and 200-day"
    elif c > f["sma50"]:
        trend = "above the 50-day, below the 200-day"
    else:
        trend = "below the 50-day, above the 200-day"
    levels = [("20-day high", f["hi20"]), ("52-week high", f["hi52"]), ("20-day low", f["lo20"]), ("52-week low", f["lo52"]),
              ("50-day", f["sma50"]), ("200-day", f["sma200"])]
    above = [(v, k) for k, v in levels if v is not None and v > c]
    below = [(v, k) for k, v in levels if v is not None and v < c]
    parts = [trend, f"{f['dist20_atr']:+.1f} ATR from the 20-day, RSI {f['rsi']:.0f}", f"volume {f['vol_ratio']:.1f}x"]
    if f["trend"]:
        parts.insert(1, _trend_text(f))
    if f["tightness"] is not None:
        parts.append(f"daily ranges of the 10 sessions before today {f['tightness']:.2f}x the 50 before")
    if above:
        v, k = min(above)
        parts.append(f"resistance {v:,.2f} ({k}, {(v / c - 1) * 100:+.1f}%)")
    if below:
        v, k = max(below)
        parts.append(f"support {v:,.2f} ({k}, {(v / c - 1) * 100:+.1f}%)")
    parts.append(f"ATR {f['atr']:,.2f} ({f['atr_pct'] * 100:.1f}%)")
    nums = {k: f[k] for k in ("close", "ret_1d", "ret_5d", "ret_20d", "atr", "atr_pct", "atr_pct_60d", "gap_sd_120d",
                              "rsi", "dist20_atr", "vol_ratio", "sma50", "sma200", "hi52", "lo52", "usd_volume",
                              "tightness", "trend", "sma50_change_20d") if k in f}
    for k in ("beta_spy", "ret_1d_beta_adj"):
        if k in f:
            nums[k] = f[k]
    if x := f.get("live"):
        nums.update({"price": x["price"], "price_at": x["at"], "live_phase": x["phase"], "live_move": x["move"],
                     "live_move_atr": x["move_atr"], "live_bars": x["bars"]})
        if x["phase"] != "regular":
            parts.insert(0, _live_text(x))
    if o := f.get("overnight"):
        nums.update({"overnight_price": o["price"], "overnight_move": o["move"], "overnight_move_atr": o["move_atr"],
                     "overnight_vs_spy_atr": o["rel_atr"], "overnight_beta_adj": o.get("beta_adj"),
                     "overnight_gap_z": o.get("gap_z"), "overnight_volume": o["volume"],
                     "overnight_dollars": o.get("dollars"), "overnight_spread": o["spread"],
                     "overnight_at": o["at"]})
        parts.insert(0, _overnight_text(o))
    if f.get("partial"):
        nums["session_minutes"] = f["partial"]["minutes"]
        parts.insert(0, f"today so far, {f['partial']['minutes']} minutes into the session, with volume projected to a full day")
    return "; ".join(parts), journal._records(pd.DataFrame([nums]))[0]


def _overnight_text(o: dict) -> str:
    """One name's overnight trading at IBKR, in words (midpoint price and dollars traded)."""
    dollars = f" (${o['dollars']:,.0f})" if o.get("dollars") else ""
    return (f"overnight at {live.clock(o['at'])}: {o['price']:,.2f} mid, {_pct(o['move'])} from the last regular close "
            f"({o['move_atr']:+.1f} ATR; {o['rel_atr']:+.1f} ATR net of SPY's {_pct(o['spy_move'])}), "
            f"{o['volume']:,.0f} shares traded{dollars}, spread {o['spread']:.2%}")


def _live_text(x: dict) -> str:
    """One name's trading outside regular hours, in words."""
    session = "after-hours" if x["phase"] == "post" else "pre-market"
    return (f"{session} at {live.clock(x['at'])}: {x['price']:,.2f}, {_pct(x['move'])} from the last regular close "
            f"({x['move_atr']:+.1f} ATR), a trade in {x['bars']} five-minute bars")


def _trend_text(f: dict) -> str:
    side = "above" if f["sma50"] > f["sma200"] else "below"
    way = "rising" if f["sma50_change_20d"] > 0 else "falling"
    return f"50-day {side} the 200-day and {way} (trend {f['trend']})"


def _features(df: pd.DataFrame) -> dict | None:
    df = df.sort_values("date").reset_index(drop=True)
    if len(df) < 60:
        return None
    c, o, h, lo, v = (df[k].to_numpy(float) for k in ("close", "open", "high", "low", "volume"))
    a = atr(df).to_numpy()
    a60 = atr(df, n=60).to_numpy()
    gaps = o[1:] / c[:-1] - 1
    gap_tail = gaps[-min(120, len(gaps)):]
    gap_sd = float(np.nanstd(gap_tail)) if len(gap_tail) >= 30 else None
    if gap_sd is not None and (np.isnan(gap_sd) or gap_sd < 0.002):
        gap_sd = 0.002
    sma = lambda n: df["close"].rolling(n).mean().to_numpy()  # noqa: E731
    s20, s50, s200 = sma(20), sma(50), sma(200)
    rng = h[-1] - lo[-1]
    prior_vol = v[-21:-1].mean()
    # True range as a share of the prior close; tr[-1] is today, which the base leaves out.
    tr = np.maximum.reduce([h[1:] - lo[1:], np.abs(h[1:] - c[:-1]), np.abs(lo[1:] - c[:-1])]) / c[:-1]
    tightness = None
    if len(tr) >= 61 and tr[-61:-11].mean() > 0:
        tightness = float(tr[-11:-1].mean() / tr[-61:-11].mean())
    trend, s50_change = None, None
    if len(c) >= 221 and not np.isnan(s200[-1]) and not np.isnan(s50[-21]):
        s50_change = float(s50[-1] / s50[-21] - 1)
        trend = "up" if s50[-1] > s200[-1] and s50_change > 0 else "down" if s50[-1] < s200[-1] and s50_change < 0 else "mixed"
    below200 = 0
    for i in range(len(c) - 2, -1, -1):
        if np.isnan(s200[i]) or c[i] >= s200[i]:
            break
        below200 += 1
    above200 = 0
    for i in range(len(c) - 2, -1, -1):
        if np.isnan(s200[i]) or c[i] <= s200[i]:
            break
        above200 += 1
    return {
        "df": df, "c": c, "o": o, "h": h, "l": lo, "v": v, "a": a, "dates": df["date"].dt.date.to_numpy(),
        "close": c[-1], "ret_1d": c[-1] / c[-2] - 1, "ret_5d": c[-1] / c[-6] - 1, "ret_20d": c[-1] / c[-21] - 1,
        "gap": o[-1] / c[-2] - 1, "atr": a[-1], "atr_pct": a[-1] / c[-1], "atr_pct_prev": a[-2] / c[-2],
        "atr_pct_60d": float(a60[-1] / c[-1]) if c[-1] else None, "gap_sd_120d": gap_sd,
        "rsi": float(rsi(df["close"]).iloc[-1]), "rsi_prev": float(rsi(df["close"]).iloc[-2]),
        "range_pos": (c[-1] - lo[-1]) / rng if rng > 0 else 0.5,
        "vol_ratio": v[-1] / prior_vol if prior_vol > 0 else 0.0, "usd_volume": float(np.median((c * v)[-20:])),
        "sma50": s50[-1], "sma200": None if np.isnan(s200[-1]) else s200[-1],
        "dist20_atr": (c[-1] - s20[-1]) / a[-1], "dist20_atr_prev": (c[-2] - s20[-2]) / a[-2],
        "hi20": h[-21:-1].max(), "lo20": lo[-21:-1].min(), "hi52": h[-253:-1].max(), "lo52": lo[-253:-1].min(),
        "hi52_close": c[-253:-1].max(), "lo52_close": c[-253:-1].min(),
        "days_below_200": below200, "days_above_200": above200, "above200_now": s200[-1] < c[-1] if not np.isnan(s200[-1]) else None,
        "down_streak": int(c[-2] < c[-3] < c[-4] < c[-5]), "up_streak": int(c[-2] > c[-3] > c[-4] > c[-5]),
        "tightness": tightness, "trend": trend, "sma50_change_20d": s50_change,
    }


def _names() -> list[str]:
    from . import profiles, smallcap

    if profiles.is_smallcap():
        return sorted(set(smallcap.screen_universe()) - set(BARS_ONLY))
    return sorted({*screen_universe(), *_groups(), *earnings.symbols()} - set(BARS_ONLY))


def build(edgar_events: dict | None = None, *, bounce: bool = False) -> dict:
    """The nightly screen, on settled daily bars (v8 two-channel + submodular ERV)."""
    from . import profiles, screen_v8

    prof = profiles.active()
    names = _names()
    frame = bars.load(names)
    as_of = frame.loc[frame["symbol"] == "SPY", "date"].max().date()
    if edgar_events is None:
        edgar_events = edgar.fetch_recent(
            [s for s in names if s not in ETFS], as_of,
            form4_single_min=prof.form4_single_min, form4_cluster_min=prof.form4_cluster_min,
        )
    return screen_v8.run_v8(frame, edgar_events=edgar_events, bounce=bounce)


def _with_live(frame: pd.DataFrame, snaps: dict[str, dict]) -> tuple[pd.DataFrame, dict[str, dict], dict[str, dict]]:
    """(the daily bars with today's bar so far added, symbol -> its trading outside regular hours, symbol -> how
    far into the session its bar is). A day whose stored bar was pulled after the close keeps that bar."""
    last = frame.groupby("symbol")["date"].max()
    add, drop, partial = [], [], {}
    for sym, snap in snaps.items():
        if sym not in last.index:
            continue
        day = pd.Timestamp(snap["date"])
        bar = live.provisional_bar(snap)
        if bar is None or day < last[sym] or (day == last[sym] and journal._bars_settled(snap["date"])):
            continue
        if day == last[sym]:   # a partial bar stored by a dashboard refresh during the session
            drop.append((sym, day))
        add.append({**bar, "symbol": sym})
        if snap["regular"]["minutes"] < live.session_minutes(snap["date"]):
            partial[sym] = {"minutes": snap["regular"]["minutes"], "fraction": snap["regular"]["fraction"]}
    if drop:
        gone = pd.MultiIndex.from_tuples(drop)
        frame = frame[~pd.MultiIndex.from_frame(frame[["symbol", "date"]]).isin(gone)]
    if add:
        frame = pd.concat([frame, pd.DataFrame(add)], ignore_index=True)
    return frame, snaps, partial


def _live_of(sym: str, f: dict, snap: dict | None, reports: dict) -> dict | None:
    """One name's latest price against its last regular close, for the live screen: after-hours once its day's
    bar is complete, pre-market before a session has a bar, otherwise the session's own move so far."""
    if not snap or snap["date"] < f["dates"][-1]:
        return None
    same_day = snap["date"] == f["dates"][-1]
    if same_day and snap.get("post"):
        phase, ext = "post", snap["post"]
    elif not same_day and snap.get("pre") and not snap.get("regular"):
        phase, ext = "pre", snap["pre"]
    elif same_day and snap.get("regular"):
        phase, ext = "regular", None
    else:
        return None
    price = ext["last"] if ext else snap["regular"]["close"]
    move = price / f["close"] - 1 if ext else f["ret_1d"]
    atrp = f["atr_pct"] if ext else f["atr_pct_prev"]
    out = {"phase": phase, "price": price, "at": snap["at"], "move": move, "move_atr": move / atrp if atrp else 0.0,
           "bars": ext["bars"] if ext else 0}
    today = snap["date"].isoformat()
    said = next((r for r in reports.get(sym, []) if r["date"] == today), None)
    if said:
        out["reported"] = f"reported today {said['session'].replace('_', ' ')}" + (
            f", EPS surprise {said['surprise_pct']:+.0f}%" if said.get("surprise_pct") is not None else "")
    return out


def _gateway_overnight(symbols: list[str]) -> tuple[dict, dict]:
    """(symbol -> bid, ask; symbol -> why none) on IBKR's overnight venue, SPY included."""
    import asyncio

    from .paper.gateway import CANARY, IBMarket

    async def ask():
        async with IBMarket(client_id=OVERNIGHT_CLIENT) as m:
            await m.quotes(sorted({*symbols, CANARY}), overnight=True, tries=2, need_books=True)
            return m.books, m.missing
    for attempt in (1, 2):   # one more try after a pause: on 2026-11-20 a timeout left a night's screen unchecked
        try:
            return asyncio.run(asyncio.wait_for(ask(), 90))
        except Exception as e:  # noqa: BLE001 - no check means nothing dropped, said in the screen
            if attempt == 2:
                return {}, {s: f"the gateway couldn't be asked ({type(e).__name__})" for s in symbols}
            time.sleep(GATEWAY_RETRY_WAIT)


def _gateway_sweep(symbols: list[str]) -> dict:
    """{"at", "quotes": symbol -> bid, ask, last, volume} from IBKR's overnight venue; {"why"} when it can't be had."""
    import asyncio

    from .paper.gateway import IBMarket, SWEEP_TIMEOUT

    async def ask():
        async with IBMarket(client_id=SWEEP_CLIENT) as m:
            return await m.sweep(symbols)
    for attempt in (1, 2):
        try:
            return {"at": datetime.now(NY).isoformat(timespec="seconds"), "quotes": asyncio.run(asyncio.wait_for(ask(), SWEEP_TIMEOUT))}
        except Exception as e:  # noqa: BLE001 - no sweep means no overnight movers, said in the screen
            if attempt == 2:
                return {"why": f"the gateway couldn't be asked ({type(e).__name__})"}
            time.sleep(GATEWAY_RETRY_WAIT)


def _checked_sweep(swept: dict) -> dict:
    """A sweep with no usable SPY quote counts as no sweep. On 2026-11-26 the gateway stopped answering part-way
    through (281 of 1,241 names blank, SPY among them): every move was measured "net of SPY's +0.0%" and the judge
    was told SPY and the sector funds weren't trading."""
    quotes = swept.get("quotes")
    if not quotes or _usable(quotes.get("SPY")) is not None:
        return swept
    blank = sum(not any(q.values()) for q in quotes.values())
    return {"why": f"the gateway sent no usable SPY quote, and nothing at all for {blank} of {len(quotes)} names"}


def _usable(q: dict | None) -> float | None:
    """The spread of an overnight quote that counts: a real overnight trade and a spread inside the cross limit."""
    from .paper import rules
    if not q or not q.get("last") or not q.get("volume") or not q.get("bid") or not q.get("ask"):
        return None
    sp = rules.spread_pct((q["bid"], q["ask"]))
    return sp if sp is not None and sp <= rules.MAX_CROSS_SPREAD else None


def _trading(q: dict | None) -> bool:
    """Whether a name is really trading overnight: a usable price and MIN_OVERNIGHT_DOLLARS traded so far."""
    return _usable(q) is not None and q["last"] * q["volume"] >= MIN_OVERNIGHT_DOLLARS


def _quiet_text(symbol: str, q: dict | None) -> str:
    if not q or not q.get("volume") or not q.get("last"):
        return f"{symbol} hasn't traded overnight"
    if q["last"] * q["volume"] >= MIN_OVERNIGHT_DOLLARS:   # traded enough, but its quote was wide when the sweep looked
        return f"{symbol}'s overnight quote was over 2% wide a few minutes earlier"
    return f"{symbol} has traded only ${q['last'] * q['volume']:,.0f} overnight"


def _overnight_of(q: dict | None, close: float, atrp: float, spy_move: float, at: str,
                  beta_spy: float = 1.0, gap_sd: float | None = None) -> dict | None:
    """One name's usable overnight midpoint price against its last regular close, or None.
    Uses bid/ask midpoint (never a stale last print outside the book) and records `_trading` ($25k+ volume)
    plus beta-adjusted gap z-score for shadow scoring."""
    if (sp := _usable(q)) is None or not close or not atrp:
        return None
    mid = (q["bid"] + q["ask"]) / 2
    move = mid / close - 1
    dollars = q["last"] * q["volume"]
    beta_adj = move - beta_spy * spy_move
    gap_z = beta_adj / gap_sd if gap_sd else None
    return {"at": at, "price": mid, "last": q["last"], "move": move, "move_atr": move / atrp, "spy_move": spy_move,
            "rel_atr": (move - spy_move) / atrp, "beta_adj": beta_adj, "gap_z": gap_z,
            "volume": q["volume"], "dollars": dollars, "trading": _trading(q), "spread": sp}


class OvernightCheck:
    """Called with each shortlist; returns the candidates to drop, {name: why}. `books` stands in for the gateway:
    a function from symbols to (books, missing), as _gateway_overnight."""

    def __init__(self, books=None, sweep: dict | None = None):
        self.ask = books or _gateway_overnight
        self.swept = (sweep or {}).get("quotes")   # None when there was no sweep: then only spreads are checked
        self.books: dict = {}
        self.missing: dict = {}
        self.unchecked: str | None = None

    def _quote(self, symbols: set[str]) -> None:
        from .paper.gateway import CANARY
        todo = sorted(symbols - set(self.books) - set(self.missing))
        if not todo or self.unchecked:
            return
        books, missing = self.ask(todo)
        if CANARY not in self.books and not books.get(CANARY):
            self.unchecked = (missing.get(CANARY) or next(iter(missing.values()), None)
                              or "the gateway sent no quote for SPY")
            return
        self.books.update(books)
        self.missing.update({s: w for s, w in missing.items() if s not in books})

    def spread(self, symbol: str) -> float | None:
        from .paper import rules
        return rules.spread_pct(self.books.get(symbol))

    def trading(self, symbol: str) -> bool:
        """Whether the sweep saw the name really trading overnight. True when there was no sweep to say."""
        return self.swept is None or _trading(self.swept.get(symbol))

    def __call__(self, top: list[dict]) -> dict[str, dict]:
        """Annotate each candidate's overnight spread and whether it can enter overnight inside MAX_OVERNIGHT_SPREAD.
        Nothing is dropped: night takes that can't enter cheaply overnight queue for 8:35 AM CT in regular hours."""
        from .paper import rules
        from .paper.gateway import no_market
        legs = {}
        for c in top:
            sides = rules._sides(c)
            if sides is None:
                continue
            hedge = None if c["kind"] == "factor" else (c.get("hedge") or "SPY")
            own = [x for x in (*sides[0], *sides[1]) if x != hedge or x == c["name"]]
            legs[c["name"]] = (own, hedge if hedge and hedge not in own else None)
        self._quote({x for own, h in legs.values() for x in (*own, *([h] if h else []))})
        if self.unchecked:
            return {}
        for c in top:
            if c["name"] not in legs:
                continue
            own, hedge = legs[c["name"]]
            wide = {x: v for x in own if (v := self.spread(x)) is not None and v > rules.MAX_OVERNIGHT_SPREAD}
            none = [x for x in own if x in self.missing and no_market(self.missing[x])]
            quiet = [x for x in own if x not in wide and x not in none and not self.trading(x)]
            c["overnight"] = {x: _pct_or_none(self.spread(x)) for x in own}
            if wide or none or quiet:
                why = [f"{x} {v:.1%} wide" for x, v in wide.items()] + [f"{x} has no overnight bid and ask" for x in none] + \
                    [_quiet_text(x, self.swept.get(x)) for x in quiet]
                c["overnight_tradeable"] = False
                c["overnight_note"] = "queues for 8:35 AM CT (" + "; ".join(why) + ")"
            else:
                c["overnight_tradeable"] = True
            if hedge:
                hs = self.spread(hedge)
                c["overnight_hedge"] = {"symbol": hedge, "spread": _pct_or_none(hs), "trading": self.trading(hedge),
                                        "tradeable": hs is not None and hs <= rules.MAX_OVERNIGHT_SPREAD and self.trading(hedge)}
        return {}

    def report(self, dropped: dict[str, dict]) -> dict:
        if self.unchecked:
            return {"checked": False, "why": f"overnight spreads weren't checked: {self.unchecked}", "dropped": []}
        return {"checked": True, "quoted": len(self.books), "dropped": list(dropped.values())}


def _pct_or_none(x: float | None) -> str | None:
    return None if x is None else f"{x:.2%}"


def build_live(slot: str, now: datetime | None = None, snaps: dict[str, dict] | None = None, books=None,
               sweep=None, edgar_events: dict | None = None, *, bounce: bool | None = None) -> dict:
    """The screen for one of the three daily passes, on the latest prices (v8 two-channel +
    Stage-0 Headline Bouncer + submodular ERV selection). `snaps` stands in for the Yahoo pull,
    `books` for the night screen's overnight quotes (OvernightCheck), `sweep` for the overnight sweep,
    and `edgar_events` for the SEC EDGAR Door-1 filing pull (pass {} in tests to skip network)."""
    from . import profiles, screen_v8
    from .paper import proposals

    prof = profiles.active()
    if slot not in prof.slots:
        raise ValueError(f"slot must be one of: {', '.join(prof.slots)} (for profile {prof.name})")
    now = now or datetime.now(NY)
    session = proposals.pass_session(slot, now)
    names = _names()
    snaps = live.fetch(names) if snaps is None else snaps
    if "SPY" not in snaps:
        raise RuntimeError("no live prices from Yahoo (SPY is missing), so there is no live screen")
    frame, snaps, partial = _with_live(bars.load(names), snaps)
    if edgar_events is None:
        edgar_events = edgar.fetch_recent(
            [s for s in names if s not in ETFS], now.date(),
            form4_single_min=prof.form4_single_min, form4_cluster_min=prof.form4_cluster_min,
        )
    swept = None
    if slot not in ("morning", "midday"):
        from .paper import entries
        if entries.venue(now) == "overnight":
            swept = _checked_sweep((sweep or _gateway_sweep)(names))
    check = (OvernightCheck(books, swept) if slot in proposals.NIGHT_KINDS else None)
    live_ctx = {"slot": slot, "session": session, "snaps": snaps, "partial": partial, "check": check, "sweep": swept}
    payload = screen_v8.run_v8(frame, live_ctx, edgar_events=edgar_events, bounce=bounce)
    if swept and swept.get("quotes"):
        payload["_sweep_quotes"] = swept
    spy = snaps["SPY"]
    payload.update({"session": session.isoformat(), "slot": slot, "live": True, "phase": spy["phase"], "prices_at": spy["at"],
                    "session_minutes": (spy.get("regular") or {}).get("minutes") if spy["phase"] == "regular" else None,
                    "priced": len(snaps)})
    return payload


def _live_basket_hit(b: dict, feats: dict[str, dict], spread: pd.Series, spy_ext: float, mode: str) -> dict | None:
    """Detect a coordinated thematic basket move outside regular hours (`mode` = 'overnight' or 'extended').
    Evaluates against both the basket's sector hedge (if quoted) and SPY, requiring breadth >= LIVE_BASKET_BREADTH."""
    members = [m["symbol"] for m in b["members"]]
    m_moves, ovn_dollars = [], 0.0
    for s in members:
        f = feats.get(s)
        if not f:
            continue
        if mode == "overnight":
            o = f.get("overnight")
            if o and o.get("price"):
                m_moves.append((s, o["move"]))
                ovn_dollars += o.get("dollars") or 0.0
        else:
            x = f.get("live")
            if x and x["phase"] != "regular" and x.get("bars", 0) >= 3:
                m_moves.append((s, x["move"]))
    if len(m_moves) < LIVE_BASKET_MIN_MEMBERS or len(m_moves) / len(members) < LIVE_BASKET_MIN_SHARE:
        return None
    if mode == "overnight" and ovn_dollars < LIVE_BASKET_MIN_OVN_DOLLARS:
        return None
    avg_mv = float(np.mean([mv for _, mv in m_moves]))
    if abs(avg_mv) < LIVE_BASKET_MIN_AVG_MOVE:
        return None
    sign = 1 if avg_mv > 0 else -1
    breadth = sum(1 for _, mv in m_moves if mv * sign > 0) / len(m_moves)
    if breadth < LIVE_BASKET_BREADTH:
        return None
    h_sym = b["hedge"]
    hf = feats.get(h_sym) or {}
    h_mv = None
    if mode == "overnight" and (ho := hf.get("overnight")):
        h_mv = ho["move"]
    elif mode != "overnight" and (hx := hf.get("live")) and hx["phase"] != "regular":
        h_mv = hx["move"]
    net_hedge = (avg_mv - h_mv) if h_mv is not None else (avg_mv - spy_ext)
    net_spy = avg_mv - spy_ext
    sd_20d = float(spread.dropna().iloc[-20:].std()) if len(spread.dropna()) >= 20 else None
    if not sd_20d or np.isnan(sd_20d) or sd_20d <= 0:
        return None
    # Overnight / extended spread move scales at ~0.45 of a full regular-session spread SD.
    gap_sd = max(sd_20d * 0.45, 0.005)
    best_rel = net_hedge if abs(net_hedge) >= abs(net_spy) else net_spy
    rel_sd = best_rel / gap_sd
    if abs(rel_sd) < LIVE_BASKET_MIN_SD or best_rel * sign <= 0:
        return None
    ordered = sorted(m_moves, key=lambda x: x[1], reverse=(sign > 0))
    leaders = ", ".join(f"{s} {_pct(mv)}" for s, mv in ordered[:4])
    h_lbl = f"{_pct(net_hedge)} vs {h_sym}, " if h_mv is not None else ""
    vol_lbl = f", ${ovn_dollars:,.0f} overnight" if mode == "overnight" else ""
    why = (f"{b['name']} {mode}: {len(m_moves)}/{len(members)} members moving together, avg {_pct(avg_mv)} "
           f"({h_lbl}{_pct(net_spy)} vs SPY, {rel_sd:+.1f} gap-sd{vol_lbl}); {leaders}")
    chart = (f"{mode} theme move: {len(m_moves)}/{len(members)} members quoted, avg {_pct(avg_mv)}, "
             f"{_pct(net_spy)} vs SPY; leaders {leaders}")
    nums = {"today": best_rel, "sd_20d": sd_20d, "today_sd": rel_sd, "avg_move": avg_mv,
            "net_spy": net_spy, "net_hedge": net_hedge, "breadth": round(breadth, 2),
            **({"overnight_dollars": round(ovn_dollars)} if mode == "overnight" else {})}
    return {"setup": "basket_big_move", "direction": "long" if sign > 0 else "short",
            "strength": float(abs(rel_sd)), "why": why, "chart": chart, "numbers": nums}


def _sweep_report(swept: dict, feats: dict[str, dict], spy_move: float) -> dict:
    """What the overnight sweep saw, for the screen and the record: how many names had a usable price, and the
    largest moves net of SPY among names actually trading overnight (>= MIN_OVERNIGHT_DOLLARS)."""
    if not swept.get("quotes"):
        return {"swept": False, "why": swept.get("why") or "the gateway sent nothing"}
    usable = {s: f["overnight"] for s, f in feats.items() if f.get("overnight")}
    trading_map = {s: o for s, o in usable.items() if o.get("trading")}
    pool = trading_map or usable
    top = sorted(pool.items(), key=lambda kv: -abs(kv[1]["rel_atr"]))[:25]
    funds = sorted(((s, q) for s, q in swept["quotes"].items() if s in ETFS and _trading(q)), key=lambda x: -x[1]["last"] * x[1]["volume"])
    return {"swept": True, "at": swept["at"], "quoted": len(swept["quotes"]), "usable": len(usable),
            "trading": sum(_trading(q) for q in swept["quotes"].values()),
            "hedges": [{"symbol": s, "spread": round(_usable(q), 5), "dollars": round(q["last"] * q["volume"])} for s, q in funds[:HEDGES_SHOWN]],
            "spy_move": round(spy_move, 5), "threshold_atr": OVERNIGHT_MOVE_ATR,
            "movers": [s for s, o in trading_map.items() if abs(o["rel_atr"]) >= OVERNIGHT_MOVE_ATR],
            "largest": [{"symbol": s, "move": round(o["move"], 5), "rel_atr": round(o["rel_atr"], 2), "volume": o["volume"],
                         "dollars": round(o.get("dollars") or 0), "spread": round(o["spread"], 5)} for s, o in top]}


def _regime_notes(as_of: date) -> list[str]:
    rows = [r for r in _regime(as_of) if r.get("pct_above_50") is not None]
    if len(rows) < 6:
        return []
    now, prev, wk = rows[-1], rows[-2], rows[-6]
    notes = []
    if (now["pct_above_50"] - 0.5) * (prev["pct_above_50"] - 0.5) < 0:
        notes.append(f"Breadth crossed 50%: {prev['pct_above_50']:.0%} to {now['pct_above_50']:.0%} of our names above their 50-day")
    if now.get("sector_corr_20d") is not None and wk.get("sector_corr_20d") is not None \
            and abs(now["sector_corr_20d"] - wk["sector_corr_20d"]) >= 0.08:
        notes.append(f"Sector correlation moved from {wk['sector_corr_20d']:.2f} to {now['sector_corr_20d']:.2f} in five sessions")
    ratio = lambda r: r["vix"] / r["vix3m"] if r.get("vix") and r.get("vix3m") else None  # noqa: E731
    if ratio(now) and ratio(prev) and (ratio(now) - 1) * (ratio(prev) - 1) < 0:
        notes.append(f"VIX/VIX3M crossed 1: {ratio(prev):.2f} to {ratio(now):.2f}")
    elif ratio(now) and ratio(now) >= 1:
        notes.append(f"VIX/VIX3M still inverted at {ratio(now):.2f}")
    return notes


def write() -> tuple[str, dict]:
    from . import storage

    payload = build()
    path = journal.JOURNAL / "screens" / f"{payload['as_of']}.json"
    storage.atomic_write_text(path, json.dumps(payload, indent=1, default=journal._json_default) + "\n")
    return str(path), payload


def live_path(session: date | str, slot: str):
    """Where a pass's live screen is kept. Its own folder, so the nightly screens stay one file a night."""
    return journal.JOURNAL / "screens" / "live" / f"{session}-{slot}.json"


def hits_path(session: date | str, slot: str):
    """Where a pass's full list of hits is kept (gzipped: about 100 hits a pass, three passes a day)."""
    return journal.JOURNAL / "screens" / "hits" / f"{session}-{slot}.json.gz"


def write_hits(payload: dict, every: dict):
    """Save every hit of a live screen beside what the scoring needs to place it in time. A screen built again for
    the same pass replaces the file, as it replaces the screen."""
    import gzip

    doc = {**{k: payload.get(k) for k in ("session", "slot", "as_of", "built_at", "prices_at", "phase", "session_minutes",
                                           "screened")},
           "listed": len(payload["candidates"]), **every}
    path = hits_path(payload["session"], payload["slot"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as out:
        out.write((json.dumps(doc, default=journal._json_default) + "\n").encode())
    tmp.replace(path)
    return path


def write_live(slot: str, now: datetime | None = None) -> tuple[str, dict]:
    from . import storage

    payload = build_live(slot, now)
    path = live_path(payload["session"], slot)
    if raw := payload.pop("_sweep_quotes", None):   # every quote the sweep saw, beside the screen
        storage.atomic_write_text(path.with_name(path.stem + "-overnight.json"), json.dumps(raw) + "\n")
    if every := payload.pop("_hits", None):   # every hit, listed or not: its own file, which no pass opens
        write_hits(payload, every)
    storage.atomic_write_text(path, json.dumps(payload, indent=1, default=journal._json_default) + "\n")
    return str(path), payload


def summary(payload: dict) -> str:
    if payload.get("live"):
        what = {"post": "after-hours", "pre": "pre-market", "regular": "the session so far"}[payload["phase"]]
        lines = [f"Live screen for the {payload['slot']} pass, session {payload['session']}: prices at "
                 f"{live.clock(payload['prices_at'])} ({what}), {payload['screened']} names, {sum(payload['hits_by_setup'].values())} hits"]
    else:
        lines = [f"Screen for {payload['as_of']} (next session {payload['next_session']}): {payload['screened']} names, "
                 f"{sum(payload['hits_by_setup'].values())} hits"]
    for c in payload["candidates"]:
        rt = f"[{c['route']}] " if c.get("route") else ""
        t_lbl = f"T{c['screen_tier']}" if c.get("screen_tier") else f"{c['score']:.2f}"
        lines.append(f"{t_lbl:<4}  {c['name']:<28} {rt}{c['setup']:<20} {c['direction']:<5}  {c['why']}")
    if ed := payload.get("edgar"):
        if ed.get("ok"):
            c = ed.get("counts") or {}
            lines.append(f"EDGAR ({ed['window'][0]}..{ed['window'][1]}): "
                         f"{c.get('8k_material', 0)} material 8-K, {c.get('8k_earnings', 0)} earnings 8-K, "
                         f"{c.get('6k', 0)} 6-K, {c.get('13d', 0)} 13D, {c.get('late', 0)} late-filing, "
                         f"{c.get('form4_buys', 0)} Form 4 buys")
        else:
            lines.append(f"EDGAR skipped: {ed.get('error', 'unavailable')}")
    if dropped_cap := payload.get("dropped_by_cap"):
        from . import profiles
        cap_n = profiles.get(payload.get("profile") or "swing").max_candidates
        lines.append(f"Outside the {cap_n}-slot cap by route: " + ", ".join(f"{k} {v}" for k, v in sorted(dropped_cap.items())))
    if payload["held_back"]:
        lines.append("Held back (earnings inside the next session): " + ", ".join(c["name"] for c in payload["held_back"]))
    if payload.get("in_book"):
        lines.append("Left out, already in the book: " + ", ".join(f"{c['name']} ({c['setup']} {c['direction']})" for c in payload["in_book"]))
    if payload.get("judged_recently"):
        lines.append("Left out, judged by a recent pass: " + ", ".join(c["name"] for c in payload["judged_recently"]))
    if (o := payload.get("overnight")) and not o["checked"]:
        lines.append(o["why"].capitalize())
    elif o:
        queued = [f"{c['name']} ({c['overnight_note']})" for c in payload["candidates"] if c.get("overnight_note")]
        if queued:
            lines.append("Enters at 8:35 AM CT if taken (overnight wider than 0.5% or quiet): " + ", ".join(queued))
    wide_hedge = [f"{c['name']} (hedge {c['overnight_hedge']['symbol']} {c['overnight_hedge']['spread'] or 'no quote'}"
                  f"{'' if c['overnight_hedge'].get('trading', True) else ', not trading'})"
                  for c in payload["candidates"] if c.get("overnight_hedge") and not c["overnight_hedge"]["tradeable"]]
    if wide_hedge:
        lines.append("Default hedge wider than 0.5% or quiet overnight (trade will queue for 8:35 AM CT unless another hedge or none is chosen): " + ", ".join(wide_hedge))
    if (s := payload.get("overnight_sweep")) and not s["swept"]:
        lines.append(f"Overnight sweep not run: {s['why']}")
    elif s:
        big = ", ".join(f"{x['symbol']} {_pct(x['move'])} ({x['rel_atr']:+.1f} ATR net)" for x in s["largest"][:8])
        lines.append(f"Overnight sweep at {live.clock(s['at'])}: {s['usable']} of {s['quoted']} names traded overnight inside a 2% "
                     f"spread; SPY {_pct(s['spy_move'])} from its close; {len(s['movers'])} movers past {s['threshold_atr']:g} ATR "
                     f"net of SPY. Largest: {big}")
        if s.get("hedges"):
            lines.append("Funds trading overnight right now, most traded first (a hedge outside this list is unlikely to fill "
                         "tonight): " + ", ".join(h["symbol"] for h in s["hedges"]))
    if (b := payload.get("bouncer")) and b.get("ran"):
        kn = ", ".join(b.get("killed_names") or [])
        k_txt = f" ({kn})" if kn else ""
        lines.append(f"Stage-0 bouncer ({b.get('model')}): scored {b.get('evaluated', 0)} hits "
                     f"({b.get('sec_excerpts', 0)} SEC excerpts), killed {b.get('killed', 0)}{k_txt} "
                     f"in {b.get('seconds', 0):.1f}s (${b.get('cost_usd', 0):.4f})")
    if themes := payload.get("theme_notes"):
        lines.append("Coordinated theme moves (context only): " + " | ".join(t["summary"] for t in themes[:4]))
    lines += payload["regime"]
    return "\n".join(lines)
