"""The candidate screen: where a research pass should look.

Code checks every stock, ETF, themed basket and factor pair we have bars for against a fixed list of setups
(journal.SETUPS) and writes the best 40 or so to journal/screens/<as_of>.json, each with the numbers that
triggered it and a one-line chart verdict. The pass researches only those. A breakout or breakdown also says
how tight the base was and which way the trend ran (TIGHT_BASE and ADJUST below). The screen never decides: it says
where to look, and every recorded idea carries its setup so results can be compared setup by setup.

Two ways to run it. `build()` is the nightly screen on settled daily bars. `build_live(slot)` is the screen for
one of the three daily passes (night, morning, midday): the same setups on the latest prices, which may be
after-hours, pre-market or a session still trading (live.py), plus the names moving sharply right now.

The night pass's takes trade in IBKR's overnight session, where a leg wider than 2% is passed on (paper/entries.py).
So the night screen asks the gateway for each candidate's overnight bid and ask before the pass sees it, and a
candidate whose own legs are wider than that, or have no overnight market, is dropped and the next name moves up:
no research on a name the book can't trade tonight (the owner, 2026-11-18). The default hedge's spread is shown,
not gated, since the pass can choose another hedge or none. If the gateway can't be asked, nothing is dropped and
the screen says so.
"""

import hashlib
import json
import random
import re
import time
from datetime import date, datetime

import numpy as np
import pandas as pd

from . import bars, earnings, edgar, journal, live
from .analytics.technicals import atr, rsi
from .config import NY
from .market import _regime, basket_library
from .universe import BARS_ONLY, BROAD, ETFS, FACTOR_PAIRS, INDUSTRIES, SECTORS, screen_universe

MIN_DOLLAR_VOLUME = 15e6
OVERNIGHT_CLIENT = 93   # the night screen's spread check: its own gateway connection, apart from the order job's
OVERNIGHT_ROUNDS = 6    # times the shortlist is refilled after dropping names that can't trade overnight
SWEEP_CLIENT = 94       # the overnight sweep's own gateway connection
# The overnight sweep (the owner, 2026-11-22): once IBKR's overnight session is open, the night screen quotes the
# whole universe there, so weekend or late news the after-hours prices never saw can still put a name on the list.
# A price counts only with a real overnight trade and a spread inside MAX_CROSS_SPREAD; most names have neither on
# a quiet night (196 of 1,113 did on 2026-11-22). A name whose overnight move, net of SPY's, is OVERNIGHT_MOVE_ATR
# of its ATRs from the last close is an overnight mover. Every sweep is kept beside the screen, mover or not.
OVERNIGHT_MOVE_ATR = 1.5
# A leg has to be trading overnight, not just quoted (the owner, 2026-11-22): the paper account fills against real
# prints, and XLU showed a 0.6% spread all evening on 209 shares and filled nothing in 12 tries. A name counts as
# trading with a usable price (above) and this many dollars traded on the overnight venue so far.
MIN_OVERNIGHT_DOLLARS = 25_000
GATEWAY_RETRY_WAIT = 10  # seconds before the night screen asks the gateway a second time
HEDGES_SHOWN = 30       # funds trading overnight that the night screen lists for the judge to hedge with
TOP = 25   # 40 from 2026-11-16 to 11-22 (20 before): at 40, most names came back thinly researched, so fewer are
           # judged and each is researched properly (the owner, 2026-11-22)
MORE = 15
HEAVY_VOLUME = 1.5
# Legacy weights kept for diagnostic scoring (`_score`), while v6 selection uses explicit priority TIERS below.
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
# v6 priority tiers (1 = highest, 5 = unjudged mechanical control). Selection ranks strictly by
# (tier, not fresh, seeded_tie_key) instead of adding incomparable `strength / 6` across setups, then shuffles
# the final <=TOP shortlist before handing it to the judge (hidden `screen_rank` preserved for scoring).
TIERS = {
    "edgar_8k": 1, "edgar_13d": 1, "edgar_late_filing": 1, "edgar_insider_buy": 1, "edgar_6k": 1,
    "edgar_8k_catalyst": 1,
    "earnings_gap_held": 2, "earnings_gap_faded": 2, "earnings_report": 2,
    "overnight_move": 3, "live_move": 3, "tape_shock": 3, "relative_strength": 3, "relative_weakness": 3,
    "basket_big_move": 3, "basket_breakout": 3, "basket_breakdown": 3, "peer_readthrough": 3,
    "breakout": 4, "breakdown": 4, "reclaim_200": 4, "lost_200": 4, "turn": 4, "factor_turn": 4,
    "stretched": 5, "basket_stretched": 5, "factor_stretched": 5,
}
# The live screen. A name is "moving now" when its latest price is LIVE_MOVE_ATR of its daily ATRs from the last
# regular close. Outside regular hours Yahoo gives no volume, so the move has to come with steady trading: a
# print in at least LIVE_MIN_BARS five-minute bars (50 minutes' worth; the after-hours session has 48 bars).
# During the session it needs LIVE_HEAVY times its usual volume, projected to a full day.
# A name a pass has judged in the last REJUDGE_SESSIONS sessions isn't a candidate again unless an SEC filing that
# verdict didn't see arrived or it has moved REJUDGE_ATR ATRs since that verdict (v6: raised from 2 to 3 to match the 3-session
# earnings lookback and stop recycling judged names across passes).
LIVE_MOVE_ATR = 2.0
LIVE_MIN_BARS = 10
LIVE_HEAVY = 2.0
REJUDGE_ATR = 1.5
REJUDGE_SESSIONS = 3
EDGAR_6K_MIN_ATR = 1.0     # Form 6-Ks carry no item codes, so require a meaningful residual move to trigger
EDGAR_6K_MIN_RESID = 0.02
# Shadow-logged triggers (recorded in hits.csv only, unseen by the judge, for ~20 sessions before switching):
SHADOW_OVN_MIN_RESID = 0.02
SHADOW_OVN_GAP_Z = 2.5
SHADOW_REL_SPY_MIN = 0.01
SHADOW_REL_FLOOR = 0.015
# Live / overnight thematic basket shocks (v6: earn 1 slot per theme when members move together outside regular hours):
LIVE_BASKET_MIN_MEMBERS = 3
LIVE_BASKET_MIN_SHARE = 0.5
LIVE_BASKET_MIN_SD = 1.5
LIVE_BASKET_MIN_AVG_MOVE = 0.015
LIVE_BASKET_MIN_OVN_DOLLARS = 250_000
LIVE_BASKET_BREADTH = 0.7
BASKET_OVERLAP_MEMBERS = 2
BASKET_TWIN_CORR = 0.85
SLOTS = ("night", "late", "late2", "late3", "late4", "morning", "midday")   # proposals.NEW_PASSES
EDGAR_SETUPS = {"edgar_8k", "edgar_8k_catalyst", "edgar_13d", "edgar_late_filing", "edgar_insider_buy", "edgar_6k"}
EARNINGS_SETUPS = {"earnings_gap_held", "earnings_gap_faded", "earnings_report"}
DISCLOSURE_SETUPS = {*EDGAR_SETUPS, *EARNINGS_SETUPS, "peer_readthrough"}
STRETCHED_SETUPS = {"stretched", "basket_stretched", "factor_stretched"}
PEER_TRIGGER_SETUPS = {"edgar_8k", "edgar_8k_catalyst", "edgar_13d", "edgar_late_filing", "edgar_6k",
                       "earnings_gap_held", "earnings_gap_faded", "live_move", "overnight_move"}


def tier_of(setup: str) -> int:
    """Priority tier for a setup (1 = disclosures, 2 = earnings, 3 = live/theme shocks, 4 = chart, 5 = stretched)."""
    return TIERS.get(setup, 4)


def _tie_key(seed: str, c: dict) -> str:
    """Deterministic hash key for seeded within-tier tie-breaking (no bias toward move size or ticker order)."""
    raw = f"{seed}|{c['name']}|{c['setup']}|{c['direction']}"
    return hashlib.sha256(raw.encode()).hexdigest()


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
# Two things about the chart behind a breakout or breakdown, recorded on every stock and ETF candidate.
# Tightness: the average daily range (true range over the prior close) of the 10 sessions before today, over
# the same for the 50 sessions before those. Under 0.75 the name had gone quiet before it broke.
# Trend: "up" when the 50-day average is above the 200-day and higher than 20 sessions ago, "down" for the
# mirror image, otherwise "mixed".
# They move the ranking only a little, and only where five years of our own bars (November 2021 to November
# 2026, about 3,600 breakouts) gave a reason: a breakout inside a downtrend lagged SPY by about 30 bp over
# the next five sessions, in four years of five, where the rest led by about 35 bp. A tight base led a loose one on
# average, but in only three years of five, so it earns a smaller nudge. A breakout with the trend did no better
# than one in a mixed trend, and breakdowns didn't depend on trend, so neither is counted. The record of
# proposals decides whether any of this stays.
TIGHT_BASE = 0.75
LOOSE_BASE = 1.0
ADJUST = {"tight_base": 0.15, "breakout_in_downtrend": -0.3}
BASE_SETUPS = {"breakout", "breakdown"}

# The shortlist is TOP slots, and each should hold a different idea.
# - A name the paper book holds, or closed within RECENT_EXIT sessions, isn't a candidate: an earnings setup
#   re-lists the same name for three nights. Fresh signals on those names go to `in_book` for the pre-close review.
# - No kind of setup takes more than MAX_PER_SETUP slots, so one kind of day (a market-wide selloff, a heavy
#   earnings week) can't fill the list. The cap is hard (the owner, 2026-11-22): from 11-16 the slots it left
#   empty were refilled from what it cut, and a third of all verdicts went to stretched names the judge took once
#   in 161. So the list can be shorter than TOP. The three stretched setups share one cap (FAMILY).
# - Funds that gave the same signal and move together (TWIN_CORR over 60 sessions) are one idea: the best-ranked
#   stays and names the others in `moved_with`.
# - A stock's default hedge is the market, sector or industry fund it has moved with most over 60 sessions,
#   unless its basket's own hedge is within KEEP_BASKET_WITHIN of that. Under MIN_HEDGE_CORR nothing hedges
#   it: SPY stays as the default and `hedge_fit.weak` says so. A fund is always set against SPY.
MAX_PER_SETUP = 6    # default cap per setup family
CAP_BY_FAMILY = {"stretched": 0, "peer_readthrough": 3, "earnings_report": 5}   # v6: stretched scored in hits.csv only (0 judged slots)
FAMILY = {"basket_stretched": "stretched", "factor_stretched": "stretched", "basket_breakdown": "breakdown",
          "basket_breakout": "breakout"}   # setups that are one kind of idea and share a cap
RECENT_EXIT = 3
TWIN_CORR = 0.9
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


def _pick_hedge(sym: str, r60: pd.DataFrame, basket_hedge: str | None) -> tuple[str, dict | None]:
    """(hedge, how well it fits) for one name from its last 60 sessions of returns."""
    if sym == "SPY":
        return "SPY", None
    if sym in ETFS:
        fit = _fit(r60[sym], r60["SPY"])
        if fit:
            fit = {**fit, "chosen": "a fund is set against the market", "weak": fit["corr_60d"] < MIN_HEDGE_CORR}
        return "SPY", fit
    fits = {f: fit for f in {*HEDGE_FUNDS, *([basket_hedge] if basket_hedge else [])}
            if f in r60 and (fit := _fit(r60[sym], r60[f]))}
    if not fits:
        return basket_hedge or "SPY", None
    best = max(sorted(fits), key=lambda f: fits[f]["corr_60d"])
    if basket_hedge in fits and fits[basket_hedge]["corr_60d"] >= fits[best]["corr_60d"] - KEEP_BASKET_WITHIN \
            and fits[basket_hedge]["corr_60d"] >= MIN_HEDGE_CORR:
        return basket_hedge, {**fits[basket_hedge], "chosen": "its basket's hedge", "weak": False}
    if fits[best]["corr_60d"] >= MIN_HEDGE_CORR:
        return best, {**fits[best], "chosen": f"the best match of {len(fits)} funds", "weak": False}
    spy = fits.get("SPY") or {"corr_60d": None, "beta_60d": None}
    return "SPY", {**spy, "chosen": f"no fund moves with it (best {best} {fits[best]['corr_60d']:+.2f}); SPY by default", "weak": True}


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


def _baskets_overlap(a: dict, b: dict, basket_spreads: dict[str, pd.Series] | None = None) -> bool:
    """True when two same-direction baskets share enough members or move closely enough to count as one theme."""
    if a["direction"] != b["direction"]:
        return False
    ma, mb = set(a.get("members") or []), set(b.get("members") or [])
    if len(ma & mb) >= BASKET_OVERLAP_MEMBERS:
        return True
    if basket_spreads and a["name"] in basket_spreads and b["name"] in basket_spreads:
        sa, sb = basket_spreads[a["name"]].iloc[-60:], basket_spreads[b["name"]].iloc[-60:]
        fit = _fit(sa, sb)
        if fit and fit["corr_60d"] >= BASKET_TWIN_CORR:
            return True
    return False


def _shortlist(ranked: list[dict], r60: pd.DataFrame, in_book: dict[str, str], judged: dict[str, dict] | None = None,
               again: list[dict] | None = None, basket_spreads: dict[str, pd.Series] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(candidates, the rest in rank order, signals on names the book holds) from every hit, best first.
    `judged` (the live screen) leaves out names a recent pass already gave a verdict; they are added to `again`."""
    held, kept = [], []
    for c in ranked:
        if c["kind"] in ("stock", "etf") and c["name"] in in_book:
            held.append({**{k: c[k] for k in ("name", "kind", "setup", "direction", "score", "why")}, "in_book": in_book[c["name"]]})
            continue
        if judged and c["name"] in judged and (why := _judged_already(c, judged[c["name"]])):
            if again is not None:
                again.append({**{k: c[k] for k in ("name", "kind", "setup", "direction", "score", "why")}, "judged": why})
            continue
        if c["kind"] == "etf":
            twin = next((k for k in kept if k["kind"] == "etf" and k["setup"] == c["setup"] and k["direction"] == c["direction"]
                         and c["name"] in r60 and k["name"] in r60 and r60[c["name"]].corr(r60[k["name"]]) >= TWIN_CORR), None)
            if twin:
                twin.setdefault("moved_with", []).append(c["name"])
                continue
        if c["kind"] == "basket":
            twin = next((k for k in kept if k["kind"] == "basket" and _baskets_overlap(c, k, basket_spreads)), None)
            if twin:
                twin.setdefault("moved_with", []).append(c["name"])
                continue
        kept.append(c)
    for c in kept:
        if c.get("moved_with"):
            c["why"] += f"; {', '.join(c['moved_with'])} gave the same signal and move with it"
    top, rest, used = [], [], {}
    for c in kept:
        kind = FAMILY.get(c["setup"], c["setup"])
        cap = CAP_BY_FAMILY.get(kind, MAX_PER_SETUP)
        if len(top) < TOP and used.get(kind, 0) < cap:
            top.append(c)
            used[kind] = used.get(kind, 0) + 1
        else:
            rest.append(c)
    return top, rest, held


def _every_hit(kept: list[dict], top: list[dict], rest: list[dict], in_book: dict[str, str], again: list[dict],
               dropped: dict[str, dict], folded: list[dict], held_back: list[dict], feats: dict[str, dict],
               shadow: list[dict] | None = None) -> dict:
    """Every name that hit a setup on this screen, on the list or not, with what the screen knew of it, where it
    ended up (`status`) and the live price of each leg of its default trade, so the names the list left out can be
    scored the way the listed ones are (the owner, 2026-11-29; paper/hits.py). Kept apart from the screen the pass
    reads: nothing here is shown to the judge.

    status: listed; list_full or setup_cap (ranked below the list, or cut by its setup's cap); in_book;
    judged_recently; twin_fund (a fund or basket that gave the same signal as a listed one and moves with it);
    overnight_spread (a night candidate dropped for its overnight market); in_basket (a stock folded into its
    flagged basket); earnings_next_session (held back: it reports inside the next session);
    shadow_overnight or shadow_rel_beta (shadow-logged v6 measurement candidates, unseen by the judge)."""
    from . import caps
    from .paper import rules
    from .universe import cap_tier

    where = {id(c): "listed" for c in top}
    used: dict[str, int] = {}
    for c in top:
        kind = FAMILY.get(c["setup"], c["setup"])
        used[kind] = used.get(kind, 0) + 1
    for c in rest:
        kind = FAMILY.get(c["setup"], c["setup"])
        where[id(c)] = "setup_cap" if used.get(kind, 0) >= CAP_BY_FAMILY.get(kind, MAX_PER_SETUP) else "list_full"
    judged = {a["name"] for a in again}
    cap_doc = caps.load()
    rows, prices = [], {}

    def add(c: dict, status: str, rank: int | None) -> None:
        sides = rules._sides(c)
        row = {k: c[k] for k in ("name", "kind", "setup", "direction", "strength", "why", "adjust", "hedge", "hedge_fit",
                                 "numbers", "next_earnings", "also", "baskets", "basket_id", "members",
                                 "members_reporting_within_5", "factor", "moved_with", "screen_tier", "fresh") if k in c}
        door, route = route_of(c["setup"], c["kind"])
        row.update({"status": status, "rank": rank, "score": round(_score(c), 3),
                    "screen_tier": c.get("screen_tier", tier_of(c["setup"])),
                    "fresh": c.get("fresh", True), "door": door, "route": route,
                    "tier": cap_tier(c["name"], c["kind"]), "market_cap": caps.of(c["name"], c["kind"], cap_doc),
                    "market_cap_as_of": (cap_doc.get("caps", {}).get(c["name"]) or {}).get("as_of") if c["kind"] == "stock" else None,
                    "long": sides[0] if sides else [], "short": sides[1] if sides else [],
                    "plan": rules.default_plan(c) if sides else None})
        for sym in [*row["long"], *row["short"]]:
            f = feats.get(sym) or {}
            if (o := f.get("overnight")) and o.get("price"):
                prices[sym] = o["price"]
            elif (x := f.get("live")) and x.get("price"):
                prices[sym] = x["price"]
        rows.append(row)

    for rank, c in enumerate(kept, 1):
        status = where.get(id(c))
        if status is None:
            status = ("overnight_spread" if c["name"] in dropped
                      else "in_book" if c["kind"] in ("stock", "etf") and c["name"] in in_book
                      else "judged_recently" if c["name"] in judged else "twin_fund")
        add(c, status, rank)
    for c in folded:
        add(c, "in_basket", None)
    for c in held_back:
        add(c, "earnings_next_session", None)
    for c in (shadow or []):
        add(c, c.get("_shadow_status", "shadow_overnight"), None)
    f_spy = feats.get("SPY") or {}
    if (o := f_spy.get("overnight")) and o.get("price"):
        prices["SPY"] = o["price"]
    elif (x := f_spy.get("live")) and x.get("price"):
        prices["SPY"] = x["price"]
    return {"hits": rows, "prices": prices}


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


def _base_text(f: dict) -> str:
    t = f["tightness"]
    word = "a tight base" if t <= TIGHT_BASE else "a loose base" if t > LOOSE_BASE else "an ordinary base"
    return f"{word}: daily ranges of the 10 sessions before today {t:.2f}x the 50 before"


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


def _symbol_hits(sym: str, f: dict, hedge: str, hedge_ret: pd.Series, spy_ret1: float, reports: dict,
                 days: _Days, edgar_hits: list[dict] | None = None) -> list[dict]:
    hits = []

    def add(setup: str, direction: int, strength: float, why: str, primary_links: list[str] | None = None,
            filed: str | None = None) -> None:
        adjust = {}
        if setup in BASE_SETUPS:
            if f["tightness"] is not None:
                why += f"; from {_base_text(f)}"
                if f["tightness"] <= TIGHT_BASE:
                    adjust["tight_base"] = ADJUST["tight_base"]
            if f["trend"]:
                against = (direction > 0 and f["trend"] == "down") or (direction < 0 and f["trend"] == "up")
                why += f"; {_trend_text(f)}{', against this trade' if against else ''}"
                if setup == "breakout" and f["trend"] == "down":
                    adjust["breakout_in_downtrend"] = ADJUST["breakout_in_downtrend"]
        if f.get("partial"):  # the session is still trading: nothing has closed yet
            why = why.replace("closed", "trading")
        entry = {"setup": setup, "direction": "long" if direction > 0 else "short", "strength": float(abs(strength)), "why": why,
                 "adjust": adjust}
        if primary_links:
            entry["primary_links"] = list(dict.fromkeys(primary_links))
        if filed:
            entry["filed"] = filed
        hits.append(entry)

    ret1, atrp = f["ret_1d"], f["atr_pct_prev"]
    edgar_hits = edgar_hits or []
    earn_links = [ev["url"] for ev in edgar_hits if ev.get("setup") == "edgar_earnings" and ev.get("url")]

    # Door 1: SEC EDGAR filings (material 8-Ks, initial 13Ds, late-filing notices, Form 4 buys, and Form 6-K + move).
    for ev in edgar_hits:
        setup = ev.get("setup")
        if setup not in EDGAR_SETUPS:
            continue
        links = ev.get("urls") or ([ev["url"]] if ev.get("url") else [])
        if setup in ("edgar_6k", "edgar_8k_catalyst"):
            # Foreign 6-Ks and Tier-2 8-K items (1.01/2.01/5.02/7.01/8.01) require a meaningful residual move to filter routine filings.
            o_now = f.get("overnight")
            x_now = f.get("live")
            if o_now and o_now.get("trading"):
                mv = o_now["beta_adj"] if o_now.get("beta_adj") is not None else o_now["move"]
                mv_lbl = f"overnight {_pct(o_now['move'])} ({o_now['move_atr']:+.1f} ATR)"
            elif x_now and x_now["phase"] != "regular" and x_now.get("bars", 0) >= 3:
                mv = x_now["move"]
                mv_lbl = f"{'after-hours' if x_now['phase'] == 'post' else 'pre-market'} {_pct(mv)} ({x_now['move_atr']:+.1f} ATR)"
            else:
                mv = f.get("ret_1d_beta_adj") if f.get("ret_1d_beta_adj") is not None else ret1
                mv_lbl = f"{_pct(ret1)} today ({ret1 / atrp:+.1f} ATR)" if atrp else f"{_pct(ret1)} today"
            mv_atr = abs(mv / atrp) if atrp else 0.0
            if mv_atr < EDGAR_6K_MIN_ATR and abs(mv) < EDGAR_6K_MIN_RESID:
                continue
            direction = 1 if mv >= 0 else -1
            add(setup, direction, max(1.0, mv_atr), f"{ev['why']}; {mv_lbl}", primary_links=links, filed=ev.get("filed"))
            continue
        direction = 1 if ev.get("direction") == "long" else -1
        strength = min(6.0, float(ev["value"]) / edgar.FORM4_SINGLE_MIN) if setup == "edgar_insider_buy" and ev.get("value") else 2.0
        add(setup, direction, strength, ev["why"], primary_links=links, filed=ev.get("filed"))

    # Door 1: Earnings in the last three sessions — gapped & held, gapped & faded, OR reported with no move bar.
    had_earnings_hit = False
    if sym not in ETFS:
        for r in reports.get(sym, []):
            k_day = days.reaction(r)
            if k_day is None or k_day not in set(f["dates"][-3:]):
                continue
            k = int(np.where(f["dates"] == k_day)[0][0])
            c, o, h, lo, v, a = f["c"], f["o"], f["h"], f["l"], f["v"], f["a"]
            gap = o[k] / c[k - 1] - 1
            gap_atr = gap / (a[k - 1] / c[k - 1])
            rng = h[k] - lo[k]
            pos = (c[k] - lo[k]) / rng if rng > 0 else 0.5
            volr = v[k] / v[max(0, k - 20):k].mean()
            day_ret = c[k] / c[k - 1] - 1
            rel = day_ret - float(hedge_ret.get(pd.Timestamp(k_day), 0.0))
            ago = len(c) - 1 - k
            when = {0: "today", 1: "yesterday"}.get(ago, f"{ago} sessions ago")
            head = f"reported {r['date']} {r['session'].replace('_', ' ')}, reacted {when}: gap {_pct(gap)} ({gap_atr:+.1f} ATR), " \
                   f"day {_pct(day_ret)}, {_pct(rel)} against {hedge}, volume {volr:.1f}x"
            if r.get("surprise_pct") is not None:
                head += f", EPS surprise {r['surprise_pct']:+.0f}%"
            gap_hit = False
            if abs(gap_atr) >= 1.5:
                d = 1 if gap > 0 else -1
                strong = pos >= 2 / 3 if d > 0 else pos <= 1 / 3
                weak = pos <= 1 / 3 if d > 0 else pos >= 2 / 3
                mid = lo[k] + rng / 2
                held = d * (c[-1] - mid) > 0
                if strong and volr >= 2 and held:
                    add("earnings_gap_held", d, gap_atr, f"{head}; closed in the {'top' if d > 0 else 'bottom'} third and still "
                        f"{'above' if d > 0 else 'below'} the middle of that day's range ({mid:,.2f})", primary_links=earn_links)
                    gap_hit = True
                elif weak:
                    add("earnings_gap_faded", -d, gap_atr, f"{head}; closed in the {'bottom' if d > 0 else 'top'} third, "
                        f"against the gap", primary_links=earn_links)
                    gap_hit = True
            surprise = r.get("surprise_pct")
            rel_atr = rel / (a[k - 1] / c[k - 1])
            if surprise is not None and surprise > 0 and rel_atr <= -1:
                add("earnings_gap_faded", -1, rel_atr, f"{head}; beat estimates and still fell against {hedge} (good news sold)",
                    primary_links=earn_links)
                gap_hit = True
            elif surprise is not None and surprise < 0 and rel_atr >= 1:
                add("earnings_gap_faded", 1, rel_atr, f"{head}; missed estimates and still rose against {hedge} (bad news bought)",
                    primary_links=earn_links)
                gap_hit = True
            if not gap_hit and ago <= 1:
                # Reported recently without a qualifying gap-held/faded setup: still surface via Door 1 (no move bar).
                # Direction comes strictly from the reaction day (never post-reaction extended-hours drift).
                move_sign = rel if rel else day_ret
                d = -1 if move_sign < 0 else 1
                note = "closed in the middle of its range" if abs(gap_atr) >= 1.5 else "reported without a large gap"
                add("earnings_report", d, max(0.5, abs(rel_atr)), f"{head}; {note}", primary_links=earn_links)
            had_earnings_hit = True
        # Catch earnings 8-Ks (Item 2.02) even when Yahoo's earnings calendar missed or mistimed the report.
        if not had_earnings_hit and earn_links:
            ev = next(e for e in edgar_hits if e.get("setup") == "edgar_earnings")
            ext_live = f.get("live") if (f.get("live") and f["live"]["phase"] != "regular") else None
            # Require at least a 0.5% extended-hours move before letting after-hours/pre-market set direction.
            if ext_live and abs(ext_live["move"]) >= 0.005:
                move_sign = ext_live["move"]
            elif abs(ret1) >= 0.005:
                move_sign = ret1
            else:
                move_sign = ext_live["move"] if ext_live else ret1
            d = -1 if move_sign < 0 else 1
            strength = max(0.5, abs(move_sign / atrp) if atrp else 0.5)
            if ext_live:
                phase_lbl = "after-hours" if ext_live["phase"] == "post" else "pre-market"
                move_txt = f"{_pct(ext_live['move'])} {phase_lbl} ({ext_live['move_atr']:+.1f} ATR), {_pct(ret1)} regular"
            else:
                move_txt = f"{_pct(ret1)} today ({ret1 / atrp:+.1f} ATR)"
            add("earnings_report", d, strength, f"{ev['why']}; {move_txt}", primary_links=earn_links, filed=ev.get("filed"))
    heavy = f["vol_ratio"] >= HEAVY_VOLUME
    move_atr = ret1 / atrp
    if heavy and f["close"] > f["hi52_close"]:
        add("breakout", 1, move_atr, f"closed at {f['close']:,.2f}, above the 52-week closing high {f['hi52_close']:,.2f}, "
            f"on {f['vol_ratio']:.1f}x volume ({_pct(ret1)}, {move_atr:+.1f} ATR)")
    elif heavy and f["close"] > f["hi20"] and ret1 > 0:
        add("breakout", 1, move_atr, f"closed at {f['close']:,.2f}, above the 20-day high {f['hi20']:,.2f}, on "
            f"{f['vol_ratio']:.1f}x volume ({_pct(ret1)}, {move_atr:+.1f} ATR)")
    if heavy and f["close"] < f["lo52_close"]:
        add("breakdown", -1, move_atr, f"closed at {f['close']:,.2f}, below the 52-week closing low {f['lo52_close']:,.2f}, "
            f"on {f['vol_ratio']:.1f}x volume ({_pct(ret1)}, {move_atr:+.1f} ATR)")
    elif heavy and f["close"] < f["lo20"] and ret1 < 0:
        add("breakdown", -1, move_atr, f"closed at {f['close']:,.2f}, below the 20-day low {f['lo20']:,.2f}, on "
            f"{f['vol_ratio']:.1f}x volume ({_pct(ret1)}, {move_atr:+.1f} ATR)")
    if heavy and f["above200_now"] and f["days_below_200"] >= 20:
        add("reclaim_200", 1, move_atr, f"closed above the 200-day ({f['sma200']:,.2f}) after {f['days_below_200']} sessions "
            f"below, on {f['vol_ratio']:.1f}x volume")
    if heavy and f["above200_now"] is False and f["days_above_200"] >= 20:
        add("lost_200", -1, move_atr, f"closed below the 200-day ({f['sma200']:,.2f}) after {f['days_above_200']} sessions "
            f"above, on {f['vol_ratio']:.1f}x volume")
    floor = max(atrp, 0.01)
    if spy_ret1 <= -0.01 and ret1 >= floor:
        add("relative_strength", 1, (ret1 - spy_ret1) / atrp, f"{_pct(ret1)} ({move_atr:+.1f} ATR) on a day SPY fell {_pct(spy_ret1)}")
    if spy_ret1 >= 0.01 and ret1 <= -floor:
        add("relative_weakness", -1, (ret1 - spy_ret1) / atrp, f"{_pct(ret1)} ({move_atr:+.1f} ATR) on a day SPY rose {_pct(spy_ret1)}")
    # Stretched: RSI or distance from the 20-day. A turn needs yesterday's stretch, a close in the day's top or
    # bottom quarter against it, and a losing (winning) streak or a move of a full ATR.
    was_low = f["rsi_prev"] <= 25 or f["dist20_atr_prev"] <= -3
    was_high = f["rsi_prev"] >= 75 or f["dist20_atr_prev"] >= 3
    if was_low and ret1 > 0 and f["range_pos"] >= 0.75 and (f["down_streak"] or move_atr >= 1):
        add("turn", 1, f["dist20_atr_prev"], f"was stretched down (RSI {f['rsi_prev']:.0f}, {f['dist20_atr_prev']:+.1f} ATR from "
            f"the 20-day) and turned: {_pct(ret1)}, closed in the top quarter of the day")
    elif was_high and ret1 < 0 and f["range_pos"] <= 0.25 and (f["up_streak"] or move_atr <= -1):
        add("turn", -1, f["dist20_atr_prev"], f"was stretched up (RSI {f['rsi_prev']:.0f}, {f['dist20_atr_prev']:+.1f} ATR from "
            f"the 20-day) and turned: {_pct(ret1)}, closed in the bottom quarter of the day")
    elif f["rsi"] <= 25 or f["dist20_atr"] <= -3:
        add("stretched", 1, f["dist20_atr"] / 3, f"stretched down: RSI {f['rsi']:.0f}, {f['dist20_atr']:+.1f} ATR from the 20-day, no turn yet")
    elif f["rsi"] >= 75 or f["dist20_atr"] >= 3:
        add("stretched", -1, f["dist20_atr"] / 3, f"stretched up: RSI {f['rsi']:.0f}, {f['dist20_atr']:+.1f} ATR from the 20-day, no turn yet")
    # Moving overnight (the night screen, once IBKR's overnight session is open), on real trading volume (>= $25k)
    # and bid/ask midpoint, net of SPY's own overnight midpoint move.
    if (o := f.get("overnight")) and o.get("trading") and abs(o["rel_atr"]) >= OVERNIGHT_MOVE_ATR:
        add("overnight_move", 1 if o["rel_atr"] > 0 else -1, o["rel_atr"], _overnight_text(o))
    # Moving now (the live screen only): outside regular hours on steady trading, or today on heavy volume.
    if x := f.get("live"):
        news = f"; {x['reported']}" if x.get("reported") else ""
        if x["phase"] != "regular" and abs(x["move_atr"]) >= LIVE_MOVE_ATR and x["bars"] >= LIVE_MIN_BARS:
            add("live_move", 1 if x["move"] > 0 else -1, x["move_atr"], _live_text(x) + news)
        elif x["phase"] == "regular" and abs(move_atr) >= LIVE_MOVE_ATR and f["vol_ratio"] >= LIVE_HEAVY:
            add("live_move", 1 if ret1 > 0 else -1, move_atr, f"{_pct(ret1)} today ({move_atr:+.1f} ATR) at {live.clock(x['at'])} on "
                f"{f['vol_ratio']:.1f}x volume{', projected to a full day' if f.get('partial') else ''}{news}")
    return hits


def _spread_hits(name: str, spread: pd.Series, stretched_setup: str, big_setup: str | None) -> tuple[list[dict], dict]:
    """Setups on a spread's daily returns (a basket against its hedge, or a factor pair)."""
    spread = spread.dropna()
    idx = (1 + spread).cumprod()
    sd = spread.iloc[-21:-1].std()
    today = spread.iloc[-1]
    mean50, std50 = idx.rolling(50).mean(), idx.rolling(50).std()
    z = ((idx - mean50) / std50).iloc[-2:]
    z_prev, z_now = float(z.iloc[0]), float(z.iloc[1])
    before = spread.iloc[-61:-11].std() if len(spread) >= 61 else None
    tightness = float(spread.iloc[-11:-1].std() / before) if before else None
    nums = {"today": today, "sd_20d": sd, "today_sd": today / sd if sd else None, "tightness": tightness, "ret_5d": idx.iloc[-1] / idx.iloc[-6] - 1,
            "ret_20d": idx.iloc[-1] / idx.iloc[-21] - 1, "z_50d": z_now, "z_50d_prev": z_prev,
            "new_20d_high": bool(idx.iloc[-1] > idx.iloc[-21:-1].max()), "new_20d_low": bool(idx.iloc[-1] < idx.iloc[-21:-1].min())}
    base = f"{name}: {_pct(today)} today ({today / sd:+.1f} sd), 5-day {_pct(nums['ret_5d'])}, 20-day {_pct(nums['ret_20d'])}, z {z_now:+.1f}"
    if tightness is not None:
        base += f", the 10 sessions before today {tightness:.2f}x as volatile as the 50 before"
    hits = []
    if big_setup:  # baskets
        if nums["new_20d_high"] and today >= sd:
            hits.append({"setup": "basket_breakout", "direction": "long", "strength": today / sd, "why": f"{base}; a 20-day high"})
        elif nums["new_20d_low"] and today <= -sd:
            hits.append({"setup": "basket_breakdown", "direction": "short", "strength": -today / sd, "why": f"{base}; a 20-day low"})
        elif abs(today) >= 2 * sd:
            hits.append({"setup": big_setup, "direction": "long" if today > 0 else "short", "strength": abs(today) / sd, "why": base})
    else:  # factor pairs: a stretch that turned against itself
        if abs(z_prev) >= 2 and np.sign(today) == -np.sign(z_prev) and abs(today) >= sd:
            hits.append({"setup": "factor_turn", "direction": "long" if today > 0 else "short", "strength": abs(z_prev),
                         "why": f"{base}; was stretched at z {z_prev:+.1f} and turned"})
    if not hits and abs(z_now) >= 2:
        hits.append({"setup": stretched_setup, "direction": "long" if z_now < 0 else "short", "strength": abs(z_now) / 2,
                     "why": f"{base}; stretched, no turn yet"})
    return hits, nums


def _names() -> list[str]:
    return sorted({*screen_universe(), *_groups(), *earnings.symbols()} - set(BARS_ONLY))


def build(edgar_events: dict | None = None, *, engine: str = "v8", bounce: bool = False) -> dict:
    """The nightly screen, on settled daily bars (live default: v8 two-channel + submodular ERV)."""
    names = _names()
    frame = bars.load(names)
    as_of = frame.loc[frame["symbol"] == "SPY", "date"].max().date()
    if edgar_events is None:
        edgar_events = edgar.fetch_recent([s for s in names if s not in ETFS], as_of)
    if engine == "v6":
        return _run(frame, edgar_events=edgar_events)
    from . import screen_v8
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
               sweep=None, edgar_events: dict | None = None, *, engine: str = "v8", bounce: bool | None = None) -> dict:
    """The screen for one of the three daily passes, on the latest prices (live default: v8 two-channel +
    Stage-0 Headline Bouncer + submodular ERV selection). `snaps` stands in for the Yahoo pull,
    `books` for the night screen's overnight quotes (OvernightCheck), `sweep` for the overnight sweep,
    and `edgar_events` for the SEC EDGAR Door-1 filing pull (pass {} in tests to skip network)."""
    from .paper import proposals

    if slot not in SLOTS:
        raise ValueError(f"slot must be one of: {', '.join(SLOTS)}")
    now = now or datetime.now(NY)
    session = proposals.pass_session(slot, now)
    names = _names()
    snaps = live.fetch(names) if snaps is None else snaps
    if "SPY" not in snaps:
        raise RuntimeError("no live prices from Yahoo (SPY is missing), so there is no live screen")
    frame, snaps, partial = _with_live(bars.load(names), snaps)
    if edgar_events is None:
        edgar_events = edgar.fetch_recent([s for s in names if s not in ETFS], now.date())
    swept = None
    if slot not in ("morning", "midday"):
        from .paper import entries
        if entries.venue(now) == "overnight":
            swept = _checked_sweep((sweep or _gateway_sweep)(names))
    check = (OvernightCheck(books, swept) if slot in proposals.NIGHT_KINDS else None)
    live_ctx = {"slot": slot, "session": session, "snaps": snaps, "partial": partial, "check": check, "sweep": swept}
    if engine == "v6":
        payload = _run(frame, live_ctx, edgar_events=edgar_events)
    else:
        from . import screen_v8
        payload = screen_v8.run_v8(frame, live_ctx, edgar_events=edgar_events, bounce=bounce)
    if swept and swept.get("quotes"):
        payload["_sweep_quotes"] = swept
    spy = snaps["SPY"]
    payload.update({"session": session.isoformat(), "slot": slot, "live": True, "phase": spy["phase"], "prices_at": spy["at"],
                    "session_minutes": (spy.get("regular") or {}).get("minutes") if spy["phase"] == "regular" else None,
                    "priced": len(snaps)})
    return payload


def _peer_readthroughs(found: list[dict], feats: dict[str, dict], groups: dict[str, list[dict]],
                       reports: dict, days: _Days, r60: pd.DataFrame) -> list[dict]:
    """Door 1 peer read-throughs: un-moved comparables in the same vetted basket as a stock with a major
    disclosure, earnings reaction, or live move."""
    already = {c["name"] for c in found if c["kind"] == "stock"}
    triggers = [c for c in found if c["kind"] == "stock" and c["setup"] in PEER_TRIGGER_SETUPS
                and (c["setup"] not in ("live_move", "overnight_move") or c["strength"] >= 1.5)]
    triggers.sort(key=lambda c: -_score(c))
    out, added = [], set()
    for src in triggers:
        sym = src["name"]
        for b in groups.get(sym, []):
            per_src = 0
            for m in b["members"]:
                peer = m["symbol"]
                if peer == sym or peer in already or peer in added or peer in ETFS or peer not in feats:
                    continue
                pf = feats[peer]
                if pf["usd_volume"] < MIN_DOLLAR_VOLUME or not pf["atr_pct"]:
                    continue
                move_atr = pf["ret_1d"] / pf["atr_pct"]
                if abs(move_atr) >= 1.0:
                    continue
                nxt = _next_report(peer, reports, days)
                if nxt and nxt["sessions_away"] is not None and nxt["sessions_away"] <= 1:
                    continue
                hedge, fit = _pick_hedge(peer, r60, b["hedge"])
                verdict, nums = _verdict(pf)
                if text := _fit_text(hedge, fit):
                    verdict += f"; {text}"
                why = (f"peer {sym} ({b['name']} basket) triggered {src['setup']} ({src['direction']}): {src['why']}; "
                       f"{peer} has moved only {_pct(pf['ret_1d'])} ({move_atr:+.1f} ATR) so far")
                cand = {
                    "name": peer, "kind": "stock", "setup": "peer_readthrough", "direction": src["direction"],
                    "strength": min(4.0, float(src["strength"])), "why": why, "adjust": {},
                    "hedge": hedge, "hedge_fit": fit, "baskets": [x["name"] for x in groups.get(peer, [])],
                    "chart": verdict, "numbers": nums,
                    "next_earnings": {k: v for k, v in nxt.items() if k != "reacts"} if nxt else None,
                    "also": [], "peer_of": sym, "peer_basket": b["name"],
                }
                if src.get("primary_links"):
                    cand["primary_links"] = list(src["primary_links"])
                out.append(cand)
                added.add(peer)
                per_src += 1
                if per_src >= 2:
                    break
    return out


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


def _run(frame: pd.DataFrame, live_: dict | None = None, edgar_events: dict | None = None) -> dict:
    groups = _groups()
    baskets = basket_library()["baskets"]
    as_of_ts = frame.loc[frame["symbol"] == "SPY", "date"].max()
    as_of = as_of_ts.date()
    frame = frame[frame["date"] <= as_of_ts]
    days = _Days(as_of)
    snaps, partial = (live_["snaps"], live_["partial"]) if live_ else ({}, {})
    swept = (live_ or {}).get("sweep")
    quotes = (swept or {}).get("quotes") or {}
    after_close = bool(live_) and snaps["SPY"]["phase"] == "post"
    reports = earnings.load().get("names", {})
    edgar_by_sym = (edgar_events or {}).get("by_symbol") or {}
    close = frame.pivot_table(index="date", columns="symbol", values="close").sort_index()
    rets = close.pct_change()
    spy_ret1 = float(rets["SPY"].iloc[-1])
    spy_q = quotes.get("SPY")
    if _usable(spy_q) is not None:
        spy_mid = (spy_q["bid"] + spy_q["ask"]) / 2
        spy_overnight = spy_mid / float(close["SPY"].iloc[-1]) - 1
    else:
        spy_overnight = 0.0
    r60 = rets.iloc[-60:]

    prev_ts = pd.Timestamp(journal.previous_trading_day(as_of))
    found, feats, held_back, shadow_hits = [], {}, [], []
    for sym, df in frame.groupby("symbol"):
        sym_max = df["date"].max()
        if sym_max != as_of_ts:
            # On live screens, keep a stock halted/delayed-open today if it has prior-day bars and a breaking
            # EDGAR filing or pre/post-market live quote so Door 1 catalysts aren't silently dropped.
            if not (live_ and sym_max >= prev_ts and (sym in edgar_by_sym or sym in snaps)):
                continue
        f = _features(df)
        if f is None:
            continue
        fit_spy = _fit(r60[sym], r60["SPY"]) if (sym != "SPY" and sym in r60 and "SPY" in r60) else None
        beta_spy = max(0.0, min(fit_spy["beta_60d"], 3.0)) if fit_spy else 1.0
        f["beta_spy"] = beta_spy
        f["ret_1d_beta_adj"] = float(f["ret_1d"] - beta_spy * spy_ret1)
        if live_:
            f["partial"] = partial.get(sym)
            f["live"] = _live_of(sym, f, snaps.get(sym), reports)
            # Never compare an overnight quote to a stale bar close (prevents split/missing-bar artifacts).
            if quotes and sym_max == as_of_ts:
                f["overnight"] = _overnight_of(quotes.get(sym), f["close"], f["atr_pct"], spy_overnight, swept["at"],
                                               beta_spy=beta_spy, gap_sd=f.get("gap_sd_120d"))
        feats[sym] = f
        is_etf = sym in ETFS
        if not is_etf and f["usd_volume"] < MIN_DOLLAR_VOLUME:
            continue
        hedge, fit = _pick_hedge(sym, r60, groups[sym][0]["hedge"] if sym in groups else None)
        hits = _symbol_hits(sym, f, hedge, rets[hedge] if hedge in rets else rets["SPY"], spy_ret1, reports, days,
                            edgar_hits=None if is_etf else edgar_by_sym.get(sym))
        # Shadow-log v6 measurement candidates (unseen by the judge; scored in hits.csv for ~20 sessions).
        o = f.get("overnight")
        shadow_ovn = bool(o and o.get("trading") and o.get("gap_z") is not None
                          and abs(o["beta_adj"]) >= SHADOW_OVN_MIN_RESID and abs(o["gap_z"]) >= SHADOW_OVN_GAP_Z)
        beta_floor = max(f["atr_pct_prev"], SHADOW_REL_FLOOR)
        shadow_rel = bool((spy_ret1 <= -SHADOW_REL_SPY_MIN and f["ret_1d_beta_adj"] >= beta_floor)
                          or (spy_ret1 >= SHADOW_REL_SPY_MIN and f["ret_1d_beta_adj"] <= -beta_floor))
        if not hits:
            if live_ and (shadow_ovn or shadow_rel):
                verdict, nums = _verdict(f)
                if text := _fit_text(hedge, fit):
                    verdict += f"; {text}"
                nxt = _next_report(sym, reports, days) if not is_etf else None
                if shadow_ovn:
                    sh_setup = "overnight_move"
                    sh_dir = "long" if o["beta_adj"] > 0 else "short"
                    sh_str = abs(o["gap_z"])
                    sh_why = f"[shadow] {_overnight_text(o)}; beta-adj {_pct(o['beta_adj'])} ({o['gap_z']:+.1f} gap-sd)"
                    sh_status = "shadow_overnight"
                else:
                    sh_setup = "relative_strength" if f["ret_1d_beta_adj"] > 0 else "relative_weakness"
                    sh_dir = "long" if f["ret_1d_beta_adj"] > 0 else "short"
                    sh_str = abs(f["ret_1d_beta_adj"] / f["atr_pct_prev"])
                    sh_why = f"[shadow] beta-adj {_pct(f['ret_1d_beta_adj'])} (beta {beta_spy:.2f}, SPY {_pct(spy_ret1)})"
                    sh_status = "shadow_rel_beta"
                shadow_hits.append({
                    "name": sym, "kind": "etf" if is_etf else "stock", "setup": sh_setup, "direction": sh_dir,
                    "strength": round(float(sh_str), 2), "why": sh_why, "adjust": {},
                    "hedge": None if sym == "SPY" else hedge, "hedge_fit": fit,
                    "baskets": [b["name"] for b in groups.get(sym, [])], "chart": verdict, "numbers": nums,
                    "next_earnings": {k: v for k, v in nxt.items() if k != "reacts"} if nxt else None,
                    "also": [], "_shadow_status": sh_status,
                })
            continue
        hits.sort(key=lambda x: (tier_of(x["setup"]), -_score(x)))
        best = hits[0]
        # Preserve any primary links gathered across all hits on this symbol (e.g. an 8-K 2.02 / 6-K link alongside a move).
        edgar_links = [ev["url"] for ev in (edgar_by_sym.get(sym) or []) if ev.get("url")] if not is_etf else []
        all_links = list(dict.fromkeys([*(u for h in hits for u in (h.get("primary_links") or [])), *edgar_links]))
        verdict, nums = _verdict(f)
        if text := _fit_text(hedge, fit):
            verdict += f"; {text}"
        nxt = _next_report(sym, reports, days) if not is_etf else None
        cand = {"name": sym, "kind": "etf" if is_etf else "stock", **best, "hedge": None if sym == "SPY" else hedge, "hedge_fit": fit,
                "baskets": [b["name"] for b in groups.get(sym, [])], "chart": verdict, "numbers": nums,
                "next_earnings": {k: v for k, v in nxt.items() if k != "reacts"} if nxt else None,
                "also": [f"{h['setup']} ({h['direction']})" for h in hits[1:]]}
        if all_links:
            cand["primary_links"] = all_links
        # A report dated today after the close is out by the time the night pass runs: the name is judged on its reaction.
        out_already = after_close and nxt and nxt["date"] == as_of.isoformat() and nxt["when"] == "after_close"
        if nxt and nxt["sessions_away"] is not None and nxt["sessions_away"] <= 1 and best["setup"] not in DISCLOSURE_SETUPS \
                and not out_already:
            held_back.append({**cand, "held_back": f"reports {nxt['date']} {nxt['when'].replace('_', ' ')}, inside the next session"})
            continue
        found.append(cand)

    found += _peer_readthroughs(found, feats, groups, reports, days, r60)

    basket_spreads: dict[str, pd.Series] = {}
    spy_live = (feats.get("SPY") or {}).get("live")
    spy_ext = spy_overnight if quotes else (spy_live["move"] if spy_live and spy_live["phase"] != "regular" else 0.0)
    ext_mode = "overnight" if quotes else ("extended" if (spy_live and spy_live["phase"] != "regular") else None)

    for b in baskets:
        members = [m["symbol"] for m in b["members"]]
        if any(s not in feats for s in members) or b["hedge"] not in rets:
            continue
        spread = rets[members].mean(axis=1, skipna=False) - rets[b["hedge"]]
        basket_spreads[b["name"]] = spread
        reporting = [s for s in members if (n := _next_report(s, reports, days)) and n["sessions_away"] is not None
                     and n["sessions_away"] <= 5]
        if len(members) - len(reporting) < 3:
            continue   # matches rules._sides(): fewer than 3 non-reporting members isn't tradable as a basket
        # Guard against missing-bar holes (e.g. SNDK 11-20..11-25): never evaluate a frozen stale spread!
        clean_spread = spread.dropna()
        basket_hit = None
        if not clean_spread.empty and clean_spread.index[-1] == as_of_ts:
            hits, nums = _spread_hits(f"{b['name']} against {b['hedge']}", spread.iloc[-260:], "basket_stretched", "basket_big_move")
            if hits:
                today = sorted(((s, feats[s]["ret_1d"]) for s in members), key=lambda x: x[1])
                up50 = sum(feats[s]["close"] > feats[s]["sma50"] for s in members)
                chart = (f"{up50} of {len(members)} members above their 50-day; best {today[-1][0]} {_pct(today[-1][1])}, "
                         f"worst {today[0][0]} {_pct(today[0][1])}; spread {nums['today_sd']:+.1f} sd today, z {nums['z_50d']:+.1f}")
                basket_hit = {"name": b["name"], "basket_id": b["id"], "kind": "basket", "members": members, "hedge": b["hedge"],
                              **hits[0], "chart": chart, "numbers": journal._records(pd.DataFrame([nums]))[0],
                              "members_reporting_within_5": reporting, "also": [], "members_flagged": []}
        # On live screens outside regular hours, also check for coordinated overnight/extended thematic basket moves.
        if live_ and ext_mode and (basket_hit is None or basket_hit["setup"] == "basket_stretched"):
            ext_hit = _live_basket_hit(b, feats, spread, spy_ext, ext_mode)
            if ext_hit:
                basket_hit = {"name": b["name"], "basket_id": b["id"], "kind": "basket", "members": members, "hedge": b["hedge"],
                              **ext_hit, "numbers": journal._records(pd.DataFrame([ext_hit["numbers"]]))[0],
                              "members_reporting_within_5": reporting, "also": [], "members_flagged": []}
        if basket_hit:
            found.append(basket_hit)

    for p in FACTOR_PAIRS:
        if p.long not in rets or p.short not in rets:
            continue
        fspread = (rets[p.long] - rets[p.short]).iloc[-260:]
        if fspread.dropna().empty or fspread.dropna().index[-1] != as_of_ts:
            continue
        hits, nums = _spread_hits(f"{p.long}/{p.short} ({p.description})", fspread,
                                  "factor_stretched", None)
        if hits:
            found.append({"name": f"{p.long}/{p.short}", "factor": p.name, "kind": "factor", "long": p.long, "short": p.short,
                          **hits[0], "chart": f"{p.description}; z {nums['z_50d']:+.1f} vs 50-day, 20-day {_pct(nums['ret_20d'])}",
                          "numbers": journal._records(pd.DataFrame([nums]))[0], "also": []})

    # A stock moving with its flagged basket is folded into the basket, unless Door 1 (disclosure/earnings/peer) is its setup.
    flagged = {c["name"]: c for c in found if c["kind"] == "basket"}
    kept, folded = [], []
    for c in found:
        if c["kind"] == "stock" and c["setup"] not in DISCLOSURE_SETUPS:
            home = next((flagged[b] for b in c["baskets"] if b in flagged and flagged[b]["direction"] == c["direction"]), None)
            if home:
                home["members_flagged"].append(f"{c['name']}: {c['setup']}")
                folded.append(c)
                continue
        kept.append(c)

    # v6 selection ordering: explicit priority tier -> freshness (`run == 1`) -> seeded hash tie-break.
    prev_keys = _prev_hit_keys(live_["session"], live_["slot"]) if live_ else set()
    seed = f"{live_['session'].isoformat()}:{live_['slot']}" if live_ else as_of.isoformat()
    for c in kept:
        c["score"] = round(_score(c), 3)
        c["strength"] = round(c["strength"], 2)
        c["door"], c["route"] = route_of(c["setup"], c["kind"])
        c["screen_tier"] = tier_of(c["setup"])
        c["fresh"] = (c["name"], c["setup"], c["direction"]) not in prev_keys
    kept.sort(key=lambda c: (c["screen_tier"], 0 if c["fresh"] else 1, _tie_key(seed, c)))

    counts: dict[str, int] = {}
    route_counts: dict[str, int] = {}
    for c in kept:
        counts[c["setup"]] = counts.get(c["setup"], 0) + 1
        route_counts[c["route"]] = route_counts.get(c["route"], 0) + 1

    in_book, judged = _book_names(days.sessions, as_of), (_judged(live_["session"]) if live_ else None)
    check = (live_ or {}).get("check")
    dropped: dict[str, dict] = {}
    for _ in range(OVERNIGHT_ROUNDS if check else 1):
        again: list[dict] = []
        top, rest, held = _shortlist([c for c in kept if c["name"] not in dropped], r60, in_book, judged, again,
                                     basket_spreads=basket_spreads)
        if not check:
            break
        new = check(top)
        if not new:
            break
        dropped.update(new)
    dropped_by_cap: dict[str, int] = {}
    for c in rest:
        dropped_by_cap[c["route"]] = dropped_by_cap.get(c["route"], 0) + 1

    # Record hidden pre-shuffle selection rank on each listed candidate; shuffle live presentation order for the judge.
    for idx, c in enumerate(top, 1):
        c["screen_rank"] = idx
    presented = list(top)
    if live_ and len(presented) > 1:
        random.Random(f"present|{seed}").shuffle(presented)
    for pos, c in enumerate(presented, 1):
        c["display_rank"] = pos

    liquid = {s for s, f in feats.items() if s not in ETFS and f["usd_volume"] >= MIN_DOLLAR_VOLUME}
    upcoming = []
    for s in liquid:
        n = _next_report(s, reports, days)
        if n and n["sessions_away"] is not None and n["sessions_away"] <= 5:
            upcoming.append({"symbol": s, "date": n["date"], "when": n["when"], "sessions_away": n["sessions_away"],
                             "baskets": [b["name"] for b in groups.get(s, [])], "usd_volume": round(feats[s]["usd_volume"])})
    upcoming.sort(key=lambda r: (r["sessions_away"], -r["usd_volume"]))

    brief_path = journal.JOURNAL / "briefs" / f"{as_of}.json"
    calendar = json.loads(brief_path.read_text()).get("forced_flows", {}).get("calendar", {}) if brief_path.exists() else {}
    events = [{"event": k, **v} for k, v in calendar.items() if isinstance(v, dict) and v.get("sessions_away", 99) <= 5]

    edgar_meta = ({k: v for k, v in edgar_events.items() if k != "by_symbol"} if edgar_events else None)
    return {
        "as_of": as_of.isoformat(),
        "built_at": datetime.now(NY).isoformat(timespec="seconds"),
        "bars_settled": journal._bars_settled(as_of),
        "next_session": days.next.isoformat(),
        "screened": len(feats),
        "hits_by_setup": counts,
        "hits_by_route": route_counts,
        "dropped_by_cap": dropped_by_cap,
        "spy_ret_1d": round(spy_ret1, 5),
        "shuffled": bool(live_),
        "candidates": presented,
        "more": [{k: c[k] for k in ("name", "kind", "setup", "door", "route", "screen_tier", "fresh", "direction", "score", "why") if k in c} for c in rest[:MORE]],
        "held_back": held_back,
        "in_book": held,
        "judged_recently": again,
        "earnings_ahead": upcoming[:40],
        "calendar_ahead": events,
        "regime": _regime_notes(as_of),
        **({"edgar": edgar_meta} if edgar_meta is not None else {}),
        **({"overnight": check.report(dropped)} if check else {}),
        **({"overnight_sweep": _sweep_report(swept, feats, spy_overnight)} if swept is not None else {}),
        # Every hit, listed or not, for the record (write_live keeps it in its own file; no pass is shown it).
        **({"_hits": _every_hit(kept, top, rest, in_book, again, dropped, folded, held_back, feats, shadow=shadow_hits)} if live_ else {}),
    }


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
        lines.append("Outside the 25-slot cap by route: " + ", ".join(f"{k} {v}" for k, v in sorted(dropped_cap.items())))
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
