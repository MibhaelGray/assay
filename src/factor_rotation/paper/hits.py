"""Every screen hit, scored: journal/dataset/hits.csv, one row per name that hit a setup on a pass's screen.

The owner, 2026-11-29: a pass judges at most 25 names, and a typical screen has about 100 hits. What the rest went
on to do says whether the screen's ranking and its caps are leaving good names off the list, and what a longer
list would add. So from 2026-11-29 every live screen saves all its hits (screen.write_hits), and this scores each
one on the mechanical default trade and plan (rules._sides, rules.default_plan): the same plan a verdict's
`default_plan_bps` is scored on.

How a row here differs from a verdict's replay, so the two aren't compared as if they were one number:

- The entry is the screen's live price when it was built, not the price when the order job acted on the pass
  (a few minutes to an hour later for a verdict, and for a night pass often an overnight price).
- The stop is checked at each close only. A verdict's stop is also replayed on 5-minute bars, which are only
  pulled for verdicts.
- Nothing says whether a hit could have been entered: spreads are measured for verdicts only.
- A listed hit is here too, scored the same way, so listed and unlisted compare like for like inside this table.

No judge set a plan for a hit its list left out, so nobody knows how long it would have been held. Beside the
default plan's result, each hit therefore carries its result at every hold from 1 to 10 sessions (the owner,
2026-11-29; the way paper/holds.py scores verdicts): `held_<n>` is out at the close of session n with no stop, and
`stopped_<n>` is the same with the default stop checked at each close. Read the whole row of them rather than
assuming one hold.

The same name often hits pass after pass. `run` counts the passes in a row it has hit on the same setup and
direction (1 is the first): count each move once by keeping `run` = 1.

Nothing here is shown to a pass. The judge never sees a hit that missed its list, or this table.
"""

import gzip
import json
from pathlib import Path

from .. import bars, caps, journal
from . import holds, learn, rules

NUMBERS = ("atr_pct", "atr_pct_60d", "beta_spy", "gap_sd_120d", "rsi", "ret_1d", "ret_1d_beta_adj", "ret_5d", "ret_20d",
           "vol_ratio", "dist20_atr", "trend", "tightness", "usd_volume", "overnight_move_atr", "overnight_beta_adj",
           "overnight_gap_z", "live_move_atr")
COLUMNS = [
    ("session", "key", "the trading session the pass was for"),
    ("pass", "key", "night, morning or midday (late/late2: extra night passes run by hand)"),
    ("built_at", "key", "when the screen was built, New York time"),
    ("name", "key", "ticker, basket or pair name"),
    ("setup", "key", "the setup it hit (its best, when it hit several)"),
    ("direction", "key", "long or short"),
    ("kind", "decision", "stock, etf, basket or factor"),
    ("door", "decision", "disclosure (something was published) or market_move (the price moved)"),
    ("route", "decision", "earnings, edgar_filing, peer_readthrough, volume_shock, macro_etf_shock or chart_control"),
    ("status", "decision", "where it ended up: listed; list_full (ranked below the list); setup_cap (cut by its setup's cap); "
                           "in_book; judged_recently; twin_fund (same signal as a listed fund/basket it moves with); overnight_spread "
                           "(dropped for its overnight market); in_basket (folded into its flagged basket); "
                           "earnings_next_session (held back: it reports inside the next session); "
                           "shadow_overnight / shadow_rel_beta (v6 shadow measurement triggers, unseen by the judge)"),
    ("listed", "decision", "True when it was one of the candidates the judge ruled on"),
    ("rank", "decision", "its place among the screen's ranked hits, 1 the top selection; blank for in_basket, held_back and shadow"),
    ("screen_tier", "decision", "v6 priority tier (1=filings, 2=earnings, 3=live/theme shocks, 4=chart, 5=stretched)"),
    ("fresh", "decision", "True when this (name, setup, direction) was not on the immediately preceding screen's hits"),
    ("channel", "decision", "v8 hit channel (A1:earnings, A2:filing, B:tape_shock, B:tape+filing)"),
    ("sector", "decision", "canonical 11-sector GICS classification used for v8 diversity selection"),
    ("tape_energy", "decision", "v8 unified Tape Surprise Energy combining sector-adjusted residual move and volume surge"),
    ("bouncer_m", "decision", "v8 Stage-0 Headline Bouncer Catalyst Materiality score (0=killed, 1=unexplained tape, 2=standard, 3=major)"),
    ("bouncer_why", "decision", "v8 Stage-0 Headline Bouncer one-line materiality note"),
    ("erv_score", "decision", "v8 Expected Research Value base score before submodular sector penalty"),
    ("marg_erv", "decision", "v8 Marginal Expected Research Value at selection time (after sector/hedge diversity penalty)"),
    ("score", "decision", "screen diagnostic score (legacy WEIGHTS in v6; ERV in v8)"),
    ("strength", "decision", "the setup's strength, before its weight"),
    ("hits", "decision", "how many hits that screen had"),
    ("list_size", "decision", "how many candidates that screen listed"),
    ("run", "decision", "passes in a row this name has hit on this setup and direction, 1 the first: keep 1 to count each move once"),
    ("tier", "decision", "universe tier: smallmid, etf_basket or large_mid"),
    ("market_cap", "decision", "the stock's market value in dollars on the last session before the pass: the latest pull (about monthly, caps.py) scaled by the stock's price change since; blank for funds, baskets and pairs"),
    ("atr_pct", "decision", "14-day Wilder ATR as a share of price"),
    ("atr_pct_60d", "decision", "slower 60-day Wilder ATR as a share of price (logged beside 14d ATR for shadow study)"),
    ("beta_spy", "decision", "60-day beta to SPY (clamped 0-3)"),
    ("gap_sd_120d", "decision", "120-session close-to-open gap standard deviation"),
    ("rsi", "decision", "14-day RSI"),
    ("ret_1d", "decision", "return on the last session"),
    ("ret_1d_beta_adj", "decision", "last-session return minus beta_spy * SPY return"),
    ("ret_5d", "decision", "return over 5 sessions"),
    ("ret_20d", "decision", "return over 20 sessions"),
    ("vol_ratio", "decision", "volume against its average"),
    ("dist20_atr", "decision", "distance from the 20-day average, in ATRs"),
    ("trend", "decision", "up, down or mixed (50-day against 200-day)"),
    ("tightness", "decision", "recent daily range against the 50 sessions before"),
    ("usd_volume", "decision", "average daily dollar volume"),
    ("overnight_move_atr", "decision", "overnight midpoint move, in ATRs (night passes)"),
    ("overnight_beta_adj", "decision", "overnight midpoint move minus beta_spy * SPY overnight midpoint move"),
    ("overnight_gap_z", "decision", "overnight beta-adjusted residual divided by gap_sd_120d"),
    ("live_move_atr", "decision", "move at the screen's live price, in ATRs"),
    ("hedge", "decision", "the hedge the screen picked"),
    ("hedge_corr", "decision", "60-day correlation with that hedge"),
    ("hedge_beta", "decision", "60-day beta to that hedge"),
    ("hedge_weak", "decision", "True when no hedge moves with it much"),
    ("next_earnings", "decision", "next earnings date the screen knew of"),
    ("long_legs", "decision", "the default trade's long side, space-separated"),
    ("short_legs", "decision", "the default trade's short side, space-separated"),
    ("horizon_days", "decision", "the default plan's hold, sessions"),
    ("stop_pct", "decision", "the default plan's stop, percent loss on the spread"),
    ("why", "decision", "the screen's one-line why"),
    ("plan_status", "outcome", "open, stopped, time or unpriced (a leg had no live price on the screen)"),
    ("settled", "outcome", "True once the plan has finished and its time limit has passed: what to count"),
    ("plan_bps", "outcome", "the default plan's result from the screen's live prices, basis points before costs (blank until it finishes)"),
    ("plan_r", "outcome", "the default plan's result in R-multiples (plan_bps / 100 / |stop_pct|), for equal-risk comparison"),
    ("plan_so_far_bps", "outcome", "its mark while open"),
    ("plan_best_bps", "outcome", "best close along the way"),
    ("plan_worst_bps", "outcome", "worst close along the way"),
    ("plan_sessions", "outcome", "sessions scored so far"),
    ("plan_exit", "outcome", "the session it finished"),
    ("plan_due", "key", "the session its time limit ends"),
    ("plan_note", "outcome", "how it ended"),
    ("spy_bps", "outcome", "the benchmark over the same days, from the screen's live price: SPY in the main book, "
                           "IWM in the small-cap book (`benchmark` names it)"),
    ("benchmark", "outcome", "the ETF `spy_bps` measured: SPY or IWM"),
    *[(f"held_{n}", "outcome", f"the default trade held {n} session{'s' if n > 1 else ''} with no stop, out at that close: "
                               "basis points before costs, from the screen's live price (blank until that close settles)")
      for n in range(1, rules.MAX_HORIZON + 1)],
    *[(f"stopped_{n}", "outcome", f"the same {n}-session hold with the default stop checked at each close")
      for n in range(1, rules.MAX_HORIZON + 1)],
]
NAMES = [c for c, _, _ in COLUMNS]
ORDER = {"night": 0, "late": 1, "late2": 2, "late3": 3, "late4": 4, "morning": 5, "midday": 6}   # within one session


def folder() -> Path:
    return journal.JOURNAL / "screens" / "hits"


def load(path: Path) -> dict | None:
    try:
        with gzip.open(path, "rt") as fh:
            return json.load(fh)
    except (OSError, ValueError, EOFError):
        return None


def every() -> list[dict]:
    """Each pass's saved hits, oldest pass first."""
    docs = [d for p in sorted(folder().glob("*.json.gz")) if (d := load(p)) and d.get("session") and d.get("slot")]
    return sorted(docs, key=lambda d: (d["session"], ORDER.get(d["slot"], 9)))


def rows(docs: list[dict] | None = None, px=None) -> list[dict]:
    """Every hit, oldest pass first, with the default plan's result so far. `docs` and `px` stand in for the saved
    files and the daily bars, for the tests."""
    docs = every() if docs is None else docs
    if not docs:
        return []
    if px is None:
        from .. import profiles

        bench = profiles.active().benchmark
        px = bars.load(sorted({s for d in docs for h in d["hits"] for s in [*h["long"], *h["short"]]} | {"SPY", bench}))
    by_day, seen = holds._table(px), {}
    indexed = learn._index_bars(px)
    closes = caps._closes(px)

    def settled(day) -> bool:
        if day not in seen:
            seen[day] = journal._bars_settled(day)
        return seen[day]

    out, before = [], {}
    for d in docs:
        marks = {"prices": d.get("prices") or {}, "at": d.get("built_at")}
        now = {}
        for h in d["hits"]:
            key = (h["name"], h["setup"], h["direction"])
            now[key] = before.get(key, 0) + 1
            res = path = None
            if h.get("plan") and (h["long"] or h["short"]) and not px.empty:
                trade = {"session": d["session"], "pass": d["slot"], "long": h["long"], "short": h["short"], "plan": h["plan"]}
                res = learn._mark_outcome(trade, px, None, marks=marks, _indexed=indexed)
                path = holds._path(trade, by_day, settled, marks=marks)   # every hold, 1 to 10 sessions
            held, stopped = (path[0], path[1]) if path else ([], [])
            done = bool(res) and res["status"] in ("time", "stopped")
            num, fit = h.get("numbers") or {}, h.get("hedge_fit") or {}
            stop_pct = ((h.get("plan") or {}).get("stop") or {}).get("spread_pct")
            plan_bps = res["bps"] if done else None
            row = {
                "session": d["session"], "pass": d["slot"], "built_at": d.get("built_at"),
                **{k: h.get(k) for k in ("name", "setup", "direction", "kind", "door", "route", "status", "rank",
                                         "screen_tier", "fresh", "channel", "sector", "tape_energy", "bouncer_m",
                                         "bouncer_why", "erv_score", "marg_erv", "score", "strength", "tier",
                                         "market_cap", "hedge", "why")},
                # the value on the pass's own day: the pull is about monthly (caps.on_day)
                "market_cap": (caps.on_day(h["market_cap"], h.get("market_cap_as_of"), d["session"], closes.get(h["name"]))
                               if h.get("market_cap") else None),
                "listed": h.get("status") == "listed", "hits": len(d["hits"]), "list_size": d.get("listed"), "run": now[key],
                **{k: num.get(k) for k in NUMBERS},
                "hedge_corr": fit.get("corr_60d"), "hedge_beta": fit.get("beta_60d"), "hedge_weak": fit.get("weak"),
                "next_earnings": (h.get("next_earnings") or {}).get("date"),
                "long_legs": " ".join(h["long"]) or None, "short_legs": " ".join(h["short"]) or None,
                "horizon_days": (h.get("plan") or {}).get("horizon_days"),
                "stop_pct": stop_pct,
                "plan_status": res["status"] if res else None, "settled": bool(done and res.get("mature")),
                "plan_bps": plan_bps,
                "plan_r": rules.r_multiple(plan_bps, stop_pct),
                "plan_so_far_bps": res["bps"] if res and not done and "bps" in res else None,
                "plan_best_bps": res.get("best_bps") if res else None, "plan_worst_bps": res.get("worst_bps") if res else None,
                "plan_sessions": res.get("sessions") if res else None, "plan_exit": res.get("exit_date") if done else None,
                "plan_due": res.get("due") if res else None, "plan_note": res.get("note") if res else None,
                "spy_bps": res.get("spy_bps") if done else None,
                "benchmark": (res.get("benchmark") or "SPY") if done and res.get("spy_bps") is not None else None,
                **{f"held_{n}": v for n, v in enumerate(held, 1)}, **{f"stopped_{n}": v for n, v in enumerate(stopped, 1)},
            }
            out.append({k: row.get(k) for k in NAMES})
        before = now
    return out
