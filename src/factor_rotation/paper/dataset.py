"""The verdict table: one row per verdict, takes and passes alike, everything known about it in one place.

    journal/dataset/verdicts.csv    one row per verdict, oldest first
    journal/dataset/versions.csv    the version ledger (versions.py) with how many verdicts each version has
    journal/dataset/README.md       what every column means, written from COLUMNS below

The owner, 2026-11-28: the flywheel is the point of the project, so what is collected has to be kept in a shape
that shows where the signal comes from. The daily JSON files stay the record: verdicts are never rewritten there,
and this table is rebuilt from them every night (`fr paper dataset`, the nightly job). So the verdict side of a row
(what the screen showed, what the judge decided) never changes once recorded. Only the outcome columns fill in as
plans and trades finish.

Long text (the structured reasoning, research reports) stays in the journal, joined by `id` (and `session`, `pass`).
"""

import csv
import json
import re
from datetime import datetime
from pathlib import Path

from .. import bars, caps, journal
from ..config import NY
from . import book, hits, learn, proposals, rules, spreads, versions

# Every column's role says when its value became known, so a study or a model can't learn from the future:
ROLES = {
    "decision": "known when the verdict was recorded: what the screen showed, the judge decided and the research found. "
                "The only columns a model may learn from",
    "outcome": "known only afterwards: the replay, the fill, the real result, the post-mortem. What a model predicts, never an input",
    "key": "ids, dates and version stamps: for joining, splitting by time and comparing versions; evidence of neither",
}
# (column, role, what it means). The order is the table's. Groups: identity, version, screen, judge, replay, real.
# A new column needs a role (tests/test_versions_dataset.py checks).
COLUMNS = [
    # identity
    ("id", "key", "verdict id, <session>-P<nn>; joins to the proposals file, book trades and research"),
    ("session", "key", "the trading session the verdict is for"),
    ("pass", "key", "night, morning or midday (late/late2: extra night passes run by hand)"),
    ("recorded_at", "key", "when the pass recorded, New York time"),
    ("repeat_of", "key", "id of the earlier verdict this one repeats: the last verdict on the same name within three sessions, "
                         "with no SEC filing that verdict didn't see and under 1.5 ATR of movement since (the screen's "
                         "re-judge rule as it stands, applied to every session). From v6 the tests count the earlier "
                         "verdict and leave this one out; earlier versions ran looser rules and are scored as they were"),
    # version
    ("version", "key", "system version: pre-v5 before session 2026-11-30, then v5 and on (versions.py)"),
    ("version_stamped", "key", "True when the version was stamped at record time; False when it is read from the session date"),
    ("fingerprint", "key", "id of the judge-and-research setup (skill, prompts, models, sizing); blank before v5"),
    ("fp_skill", "key", "hash of the swing-pass skill"),
    ("fp_prompts", "key", "hash of the headless pass prompts"),
    ("fp_screen", "key", "hash of the screen code and universe"),
    ("fp_sizing", "key", "hash of the sizing rules"),
    ("judge_model", "key", "model the judge ran on"),
    ("judge_effort", "key", "the judge's effort"),
    ("agent_model", "key", "model the research agents run on by default"),
    ("commit", "key", "git commit the pass ran on (+edits when the code had uncommitted changes)"),
    # what the screen saw
    ("name", "decision", "ticker, basket or pair name"),
    ("kind", "decision", "stock, etf, basket, factor or own (the judge's own idea)"),
    ("direction", "decision", "long or short"),
    ("setup", "decision", "the screen setup that put it on the list"),
    ("door", "decision", "disclosure (something was published) or market_move (the price moved)"),
    ("route", "decision", "earnings, edgar_filing, peer_readthrough, volume_shock, macro_etf_shock, chart_control or own"),
    ("door_recorded", "decision", "True when the screen recorded door and route (from 2026-11-25); False when derived from the setup"),
    ("tier", "decision", "universe tier: smallmid ($600M to $10B, $15M a day; originally $600M-$3B / $25M from 2026-11-29, expanded 2026-12-05), etf_basket (fund, basket or factor pair) or large_mid (the rest)"),
    ("tier_recorded", "decision", "True when the tier was stamped as the verdict was recorded (from 2026-11-29); False when read from today's lists"),
    ("market_cap", "decision", "the stock's market value in dollars on the last session before the verdict: the latest pull (about monthly, caps.py) scaled by the stock's price change since it was pulled; blank for funds, baskets, pairs and the judge's own ideas"),
    ("market_cap_recorded", "decision", "True when the value was stamped as the verdict was recorded (from 2026-11-29); False when looked up afterwards (`fr caps --past`: also corrected for shares issued or bought back, where Yahoo keeps a history)"),
    ("screen_rank", "decision", "its hidden pre-shuffle selection rank on that pass's screen (#1 is top priority)"),
    ("screen_tier", "decision", "v6 screen priority tier (1=filings, 2=earnings, 3=live/theme shocks, 4=chart, 5=stretched)"),
    ("screen_size", "decision", "how many candidates the screen passed to the judge"),
    ("screen_score", "decision", "the screen's score"),
    ("setup_hits", "decision", "how many names hit this setup on that screen, before the per-setup cap"),
    ("setup_dropped", "decision", "how many of those the per-setup cap dropped"),
    ("spy_ret_1d", "decision", "SPY's return on the screen's last session"),
    ("iwm_ret_1d", "decision", "IWM's (Russell 2000) return on the screen's last session; small-cap book only"),
    ("regime", "decision", "the screen's market-regime notes, joined by ' | '"),
    ("atr_pct", "decision", "average true range as a share of price"),
    ("rsi", "decision", "14-day RSI"),
    ("ret_1d", "decision", "return on the last session"),
    ("ret_5d", "decision", "return over 5 sessions"),
    ("ret_20d", "decision", "return over 20 sessions"),
    ("vol_ratio", "decision", "volume against its average"),
    ("dist20_atr", "decision", "distance from the 20-day average, in ATRs"),
    ("trend", "decision", "up, down or mixed (50-day against 200-day)"),
    ("tightness", "decision", "recent daily range against the 50 sessions before (under 0.75: quiet before it moved)"),
    ("usd_volume", "decision", "average daily dollar volume"),
    ("overnight_move_atr", "decision", "overnight move, in ATRs (night passes)"),
    ("live_move_atr", "decision", "move at the pass's live price, in ATRs"),
    ("hedge", "decision", "the hedge the screen suggested"),
    ("hedge_corr", "decision", "60-day correlation with that hedge"),
    ("hedge_beta", "decision", "60-day beta to that hedge"),
    ("hedge_weak", "decision", "True when no hedge moves with it much"),
    ("next_earnings", "decision", "next earnings date the screen knew of"),
    ("biotech", "decision", "small-cap book: True when the stock is tagged biotech (binary trial or FDA gap risk); blank in the main book"),
    ("smallcap_warning", "decision", "small-cap book: the screen's base-rate warning (a heavy-volume up spike with no filing tends to fade); blank otherwise"),
    # what the judge decided
    ("decision", "decision", "take or pass"),
    ("verdict", "decision", "take, pass, or a finer label from learn.py"),
    ("conviction", "decision", "1-5"),
    ("p_win", "decision", "the judge's chance the plan makes money, 5-95 (required from v5)"),
    ("scale", "decision", "conviction scale: 1 before Conviction v2, 2 from v5"),
    ("rank", "decision", "the judge's rank among the pass's verdicts"),
    ("ranked", "decision", "how many verdicts the pass ranked"),
    ("legs", "decision", "what the plan holds, as text"),
    ("structure", "decision", "pair (long and short legs), outright_long, outright_short, or none (no legs)"),
    ("long_legs", "decision", "tickers held long, space-separated"),
    ("short_legs", "decision", "tickers held short, space-separated"),
    ("n_long", "decision", "how many long legs"),
    ("n_short", "decision", "how many short legs"),
    ("hedge_legs", "decision", "in a pair, the legs on the other side from `direction` (the hedge); blank for an outright trade"),
    ("custom", "decision", "True when the judge changed the default legs or plan"),
    ("horizon_days", "decision", "planned hold, sessions"),
    ("stop_pct", "decision", "the plan's stop, percent loss on the spread"),
    ("through_earnings", "decision", "the judge's note when the plan holds through earnings"),
    ("leg_corr", "decision", "60-day correlation of the plan's two sides"),
    ("leg_beta", "decision", "60-day beta of the plan's two sides"),
    ("reasoning_recorded", "decision", "True when the structured reasoning (what changed, story, chart, coming, case against) was recorded"),
    ("research_agents", "decision", "research agents that covered the name in that pass"),
    ("research_searches", "decision", "web searches on the name, over its agents"),
    ("research_reads", "decision", "pages read on the name, over its agents"),
    ("research_chars", "decision", "length of the agents' reports on the name"),
    ("reason", "decision", "the judge's reason"),
    ("wrong_if", "decision", "what would prove it wrong"),
    ("screen_why", "decision", "the screen's one-line why"),
    # replay: every verdict, from the pass's prices, before costs
    ("plan_status", "outcome", "open, stopped, time or unpriced"),
    ("settled", "outcome", "True once the plan has finished and its time limit has passed: what the tests count"),
    ("plan_bps", "outcome", "the plan's result, basis points before costs (blank until it finishes)"),
    ("plan_r", "outcome", "the plan's result in R-multiples (plan_bps / 100 / |stop_pct|), for equal-risk comparison across stop widths"),
    ("plan_so_far_bps", "outcome", "the plan's mark while open"),
    ("plan_best_bps", "outcome", "best point along the way"),
    ("plan_worst_bps", "outcome", "worst point along the way"),
    ("plan_sessions", "outcome", "sessions scored so far"),
    ("plan_exit", "outcome", "the session it finished"),
    ("plan_due", "key", "the session its time limit ends (known at record time; for splitting by date)"),
    ("plan_note", "outcome", "how it ended"),
    ("spy_bps", "outcome", "the benchmark over the same days: SPY in the main book, IWM (Russell 2000) in the small-cap book; "
                           "`benchmark` names it. The name stays spy_bps so the main book's history keeps one column"),
    ("benchmark", "outcome", "the ETF `spy_bps` measured: SPY or IWM (blank until the plan finishes)"),
    ("default_plan_bps", "outcome", "the same verdict scored on the default legs and plan: the like-for-like take-vs-pass number"),
    ("outright_bps", "outcome", "scored without its hedge"),
    ("hedged_bps", "outcome", "scored with its hedge"),
    # real: takes the book traded
    ("spread_at_pass", "decision", "widest leg's bid-ask spread, as a share of the midpoint, when the order job handled the pass "
                                   "(paper/spreads.py; from 2026-11-29)"),
    ("tradeable_at_pass", "decision", "every leg quoted inside the entry limit of the session trading then (0.5% regular "
                                      "and overnight, 2% extended); blank when not measured or the gateway failed"),
    ("spread_next_open", "outcome", "night passes: widest leg spread at 8:35 AM CT, when night takes too wide overnight enter"),
    ("tradeable", "outcome", "could the book have entered it the way it enters takes: True, False, or blank for unknown. "
                             "Count replays where True; a False was never available at the replay's price"),
    ("tradeable_source", "outcome", "fill (a take traded, or was passed on for its spread), measured (the spread looks), "
                                    "or unknown (no look; everything before 2026-11-29 but the takes' fills)"),
    ("fill_status", "outcome", "filled or unfilled (takes only)"),
    ("unfilled_reason", "outcome", "why a take didn't fill: gateway fault, spread or liquidity, capital cap"),
    ("trade_id", "outcome", "the book's trade id (an outcome: only a take that filled has one)"),
    ("trade_state", "outcome", "open or closed"),
    ("entry_date", "outcome", "session it entered"),
    ("exit_date", "outcome", "session it exited"),
    ("notional_usd", "outcome", "dollars on, as filled"),
    ("book_share", "outcome", "notional as a share of the book's capital"),
    ("notional_planned", "outcome", "dollars a side the order job sized the take at, filled or not (none when a cap dropped it first)"),
    ("as_planned", "outcome", "in the as-planned book: it filled, or only a gateway fault kept it out (a take the spread limit, the chase limit or a cap kept out is not)"),
    ("as_planned_entry", "outcome", "the planned entry: `pass` (the pass's marks) or `spread` (the quotes of its first orders, after waiting on the spread rule)"),
    ("as_planned_bps", "outcome", "plan result from the planned entry so far, basis points, before costs"),
    ("as_planned_usd", "outcome", "as_planned_bps on notional_planned, dollars, before costs"),
    ("pnl_usd", "outcome", "profit or loss after commissions, dollars"),
    ("commission_usd", "outcome", "commissions, dollars"),
    ("paper_bps", "outcome", "real result after commissions, basis points of notional (closed trades)"),
    ("paper_r", "outcome", "closed trade real result in R-multiples (paper_bps / 100 / |stop_pct|)"),
    ("real_minus_replay_bps", "outcome", "paper_bps minus plan_bps: how far the replay was from what the book got"),
    ("slippage_bps", "outcome", "real result against the book's own model of entry and exit prices"),
    ("exit_reason", "outcome", "why it closed: stop, time limit, review, close job"),
    ("managed", "outcome", "early exit or extended, when a pass's review changed the plan"),
    ("tag", "outcome", "post-mortem tag: right_reason, right_luck, thesis_broke or noise"),
    ("lesson", "outcome", "post-mortem lesson"),
    ("fills", "outcome", "each leg as filled: side shares symbol entry -> exit"),
    ("filled_structure", "outcome", "the shape the book actually held: pair, outright_long or outright_short (a pair whose "
                                    "hedge never filled shows as outright); blank if nothing filled"),
]
NAMES = [c for c, _, _ in COLUMNS]
ROLE = {c: r for c, r, _ in COLUMNS}


def folder() -> Path:
    return journal.JOURNAL / "dataset"


def _screen_rank(source: str | None) -> int | None:
    m = re.search(r"#(\d+)\s*$", source or "")
    return int(m.group(1)) if m else None


def _load(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except (OSError, ValueError):
        return None


class _Cache:
    """The day files a row reads, each read once."""

    def __init__(self):
        self.files: dict[Path, dict | None] = {}

    def get(self, path: Path) -> dict | None:
        if path not in self.files:
            self.files[path] = _load(path)
        return self.files[path]

    def screen(self, session: str, kind: str) -> dict | None:
        return self.get(journal.JOURNAL / "screens" / "live" / f"{session}-{kind}.json")

    def research(self, session: str, recorded_at: str | None, name: str) -> dict:
        """Depth for one name: the pass's measured research closest in time to when it recorded, and its reports."""
        doc = self.get(proposals.root() / "research" / f"{session}.json") or {}
        passes = [p for p in doc.get("passes", []) if p.get("at")]
        out: dict = {}
        if passes and recorded_at:
            at = datetime.fromisoformat(recorded_at)
            best = min(passes, key=lambda p: abs((datetime.fromisoformat(p["at"]) - at).total_seconds()))
            if abs((datetime.fromisoformat(best["at"]) - at).total_seconds()) < 6 * 3600:
                r = (best.get("names") or {}).get(name)
                if r:
                    out = {"research_agents": r.get("agents"), "research_searches": r.get("searches"), "research_reads": r.get("reads")}
        return out

    def reports(self, session: str, kind: str, name: str) -> int | None:
        doc = self.get(journal.JOURNAL / "research" / "agents" / f"{session}-{kind}.json")
        if not doc:
            return None
        return sum(len(a.get("report") or "") for run in doc.get("runs", []) for a in run.get("agents", []) if name in (a.get("names") or []))


def structure(longs: list, shorts: list) -> str:
    """pair, outright_long, outright_short or none."""
    return "pair" if longs and shorts else "outright_long" if longs else "outright_short" if shorts else "none"


def _legs(p: dict) -> dict:
    longs, shorts = list(p.get("long") or []), list(p.get("short") or [])
    hedge = (shorts if p.get("direction") == "long" else longs) if longs and shorts else []
    return {"structure": structure(longs, shorts), "long_legs": " ".join(longs) or None, "short_legs": " ".join(shorts) or None,
            "n_long": len(longs), "n_short": len(shorts), "hedge_legs": " ".join(hedge) or None}


def _market_cap(p: dict, closes: dict, past: dict) -> dict:
    """The stock's market value on the last session before its verdict, and whether it was stamped when recorded."""
    if p.get("market_cap"):
        return {"market_cap": caps.on_day(p["market_cap"], p.get("market_cap_as_of"), p["session"], closes.get(p["name"])),
                "market_cap_recorded": True}
    return {"market_cap": caps.past_of(p["name"], p["session"], past) if p.get("kind") == "stock" else None,
            "market_cap_recorded": False}


def rows() -> list[dict]:
    """Every verdict, oldest first, with its outcome so far."""
    props = {p["id"]: p for p in proposals.every()}
    outs = {r["id"]: r for r in learn.outcomes()}
    trades = {t["proposal_id"]: t for t in book.trades() if book.book_of(t) == book.MAIN and t.get("proposal_id")}
    real = {r["proposal_id"]: r for r in book.rows(book.MAIN) if r.get("proposal_id")}
    try:
        capital = book.capital(book.MAIN)
    except Exception:  # noqa: BLE001  (an old journal with no book.json)
        capital = None
    cache = _Cache()
    # Market values (caps.py): a stamped one is scaled from the day it was pulled to the verdict's own day; a verdict
    # recorded without one reads the lookup `fr caps --past` made.
    stocks = sorted({p["name"] for p in props.values() if p.get("market_cap")})
    closes = caps._closes(bars.load(stocks)) if stocks else {}
    past = caps.load_past()
    out = []
    for pid, p in props.items():
        o = outs.get(pid, {})
        sig = p.get("signal") or {}
        num = sig.get("numbers") or {}
        fit = sig.get("hedge_fit") or {}
        stats = p.get("stats") or {}
        fp = p.get("fingerprint") or {}
        screen = cache.screen(p["session"], p["pass"]) or {}
        t, r = trades.get(pid), real.get(pid)
        notional = None
        if t:
            notional = rules.filled_notional(t, t["held"]) if t.get("held") else float(t.get("notional") or 0) or None
        row = {
            "id": pid, "session": p["session"], "pass": p["pass"], "recorded_at": p.get("recorded_at"),
            "repeat_of": o.get("repeat_of"),
            "version": p.get("version") or versions.label(p["session"]), "version_stamped": "version" in p,
            "fingerprint": fp.get("id"), "fp_skill": fp.get("skill"), "fp_prompts": fp.get("prompts"),
            "fp_screen": fp.get("screen"), "fp_sizing": fp.get("sizing"),
            "judge_model": fp.get("judge_model") or p.get("judge"), "judge_effort": fp.get("judge_effort"),
            "agent_model": fp.get("agent_model"), "commit": fp.get("commit"),
            "name": p["name"], "kind": p["kind"], "direction": p["direction"], "setup": p["setup"],
            "door": o.get("door"), "route": o.get("route"), "door_recorded": bool(p.get("door") or sig.get("door")),
            "tier": o.get("tier"), "tier_recorded": bool(o.get("tier_recorded")),
            **_market_cap(p, closes, past),
            "screen_rank": sig.get("screen_rank") or _screen_rank(p.get("source")),
            "screen_tier": sig.get("screen_tier"),
            "screen_size": len(screen.get("candidates") or []) or None,
            "screen_score": sig.get("score"),
            "setup_hits": (screen.get("hits_by_setup") or {}).get(p["setup"]),
            "setup_dropped": (screen.get("dropped_by_cap") or {}).get(p["setup"]) if isinstance(screen.get("dropped_by_cap"), dict) else None,
            "spy_ret_1d": screen.get("spy_ret_1d"), "iwm_ret_1d": screen.get("iwm_ret_1d"),
            "regime": " | ".join(screen["regime"]) if isinstance(screen.get("regime"), list) else screen.get("regime"),
            **{k: num.get(k) for k in ("atr_pct", "rsi", "ret_1d", "ret_5d", "ret_20d", "vol_ratio", "dist20_atr", "trend",
                                       "tightness", "usd_volume", "overnight_move_atr", "live_move_atr")},
            "hedge": sig.get("hedge"), "hedge_corr": fit.get("corr_60d"), "hedge_beta": fit.get("beta_60d"),
            "hedge_weak": fit.get("weak"), "next_earnings": sig.get("next_earnings"),
            "biotech": sig.get("biotech"), "smallcap_warning": sig.get("smallcap_warning"),
            "decision": p["decision"], "verdict": o.get("verdict"), "conviction": p["conviction"], "p_win": p.get("p_win"),
            "scale": p.get("scale", 1), "rank": p.get("rank"), "ranked": p.get("ranked"), "legs": o.get("legs"),
            **_legs(p), "custom": o.get("custom"), "horizon_days": o.get("horizon_days"), "stop_pct": o.get("stop_pct"),
            "through_earnings": p.get("through_earnings"), "leg_corr": stats.get("corr_60d"), "leg_beta": stats.get("beta_60d"),
            "reasoning_recorded": bool(p.get("reasoning")),
            **cache.research(p["session"], p.get("recorded_at"), p["name"]),
            "research_chars": cache.reports(p["session"], p["pass"], p["name"]),
            "reason": p.get("reason"), "wrong_if": p.get("wrong_if"), "screen_why": sig.get("why"),
            "plan_status": o.get("plan_status"), "settled": learn._settled(o) if o else False,
            **{k: o.get(k) for k in ("plan_bps", "plan_so_far_bps", "plan_best_bps", "plan_worst_bps", "plan_sessions",
                                     "plan_exit", "plan_due", "plan_note", "spy_bps", "benchmark", "default_plan_bps",
                                     "outright_bps", "hedged_bps", "fill_status", "unfilled_reason", "trade_id",
                                     "paper_bps", "exit_reason", "managed", "tag", "lesson",
                                     "notional_planned", "as_planned", "as_planned_entry", "as_planned_bps",
                                     "as_planned_usd")},
            "plan_r": rules.r_multiple(o.get("plan_bps"), o.get("stop_pct")),
            "paper_r": rules.r_multiple(o.get("paper_bps"), o.get("stop_pct")),
            "trade_state": o.get("state"),
            "entry_date": r and r.get("entry_date"), "exit_date": r and r.get("exit_date"),
            "notional_usd": round(notional, 2) if notional else None,
            "book_share": round(notional / capital, 5) if notional and capital else None,
            "pnl_usd": r and r.get("pnl"), "commission_usd": r and r.get("commission"),
            "real_minus_replay_bps": (round(o["paper_bps"] - o["plan_bps"], 1)
                                      if o.get("paper_bps") is not None and o.get("plan_bps") is not None else None),
            "slippage_bps": r and r.get("slippage_bps"),
            "filled_structure": (structure([h for h in t["held"] if h["side"] == "long"], [h for h in t["held"] if h["side"] == "short"])
                                 if t and t.get("held") else None),
            **spreads.verdict(p, cache.get(spreads.path(p["session"])), o.get("fill_status"), o.get("unfilled_reason")),
            "fills": "; ".join(f"{leg['side']} {leg['shares']} {leg['symbol']} {leg['entry']:g} -> {leg['last']:g}"
                               for leg in (r or {}).get("leg_detail") or []) or None,
        }
        out.append({k: row.get(k) for k in NAMES})
    return sorted(out, key=lambda x: (x["session"], x["recorded_at"] or "", x["id"]))


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return v


def _write_csv(path: Path, names: list[str], table: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=names, lineterminator="\n")
        w.writeheader()
        for row in table:
            w.writerow({k: _cell(row.get(k)) for k in names})
    tmp.replace(path)


def _versions(table: list[dict]) -> list[dict]:
    out = []
    for i, v in enumerate(versions.VERSIONS):
        mine = [r for r in table if r["version"] == v["label"]]
        nxt = versions.VERSIONS[i + 1]["from"] if i + 1 < len(versions.VERSIONS) else None
        out.append({"label": v["label"], "from": v["from"] or (min(r["session"] for r in mine) if mine else None),
                    "until": nxt, "note": v["note"], "verdicts": len(mine),
                    "takes": sum(r["decision"] == "take" for r in mine),
                    "settled": sum(bool(r["settled"]) for r in mine),
                    "settled_takes": sum(bool(r["settled"]) and r["decision"] == "take" for r in mine),
                    "closed_trades": sum(r["trade_state"] == "closed" for r in mine),
                    "fingerprints": " ".join(sorted({r["fingerprint"] for r in mine if r["fingerprint"]}))})
    return out


def _readme(built: str, n: int, hit_count: int = 0) -> str:
    lines = ["# The verdict table", "",
             f"Rebuilt by `uv run fr paper dataset` (the nightly job). Last built {built}, {n} verdicts. "
             "Don't edit these files: they are rebuilt from the journal's day files, which stay the record.", "",
             "- `verdicts.csv`: one row per verdict, takes and passes alike. The verdict columns never change once "
             "recorded; the outcome columns fill in as plans and trades finish.",
             "- `versions.csv`: the version ledger (src/factor_rotation/paper/versions.py) with counts.",
             "- `columns.csv`: every column with its role and meaning, for scripts.",
             f"- `hits.csv` ({hit_count} rows; columns in `hits_columns.csv`): every name that hit a setup on a pass's screen "
             "from 2026-11-29, on the judge's list or not, scored on the default trade and plan from the screen's live "
             "price. It answers what the list left out. Its replay is not a verdict's: the entry is the screen's price, "
             "the stop is checked at closes only, and nothing says a hit could have been entered "
             "(src/factor_rotation/paper/hits.py). Keep `run` = 1 to count a name that hits pass after pass once.", "",
             "Every column has a role, which says when its value became known:", "",
             *[f"- **{r}**: {d}." for r, d in ROLES.items()], "",
             "To study or train on the table: inputs are the `decision` columns only, the target is one `outcome` column, "
             "and splits go by `session` (trades overlap in time, so a random split leaks).", "",
             "Long text (the judge's structured reasoning, the research reports) stays in the journal, joined by `id`, "
             "`session` and `pass`: journal/paper/proposals/<session>.json and journal/research/agents/<session>-<pass>.json.", "",
             "Replay results (`plan_bps` and the like) are before costs; the tests take 25 bp off. `paper_bps` is after commissions.", "",
             "| column | role | meaning |", "|---|---|---|"]
    lines += [f"| `{c}` | {r} | {d} |" for c, r, d in COLUMNS]
    return "\n".join(lines) + "\n"


def build() -> dict:
    """Rebuild the table. Returns where it went and the counts."""
    table = rows()
    vs = _versions(table)
    d = folder()
    _write_csv(d / "verdicts.csv", NAMES, table)
    _write_csv(d / "versions.csv", list(vs[0]) if vs else ["label"], vs)
    _write_csv(d / "columns.csv", ["column", "role", "meaning"], [{"column": c, "role": r, "meaning": m} for c, r, m in COLUMNS])
    # Every screen hit, listed or not, scored on the default plan (paper/hits.py): its own table, since a hit the
    # list left out has no verdict.
    hit_rows = hits.rows()
    _write_csv(d / "hits.csv", hits.NAMES, hit_rows)
    _write_csv(d / "hits_columns.csv", ["column", "role", "meaning"], [{"column": c, "role": r, "meaning": m} for c, r, m in hits.COLUMNS])
    built = datetime.now(NY).isoformat(timespec="minutes")
    (d / "README.md").write_text(_readme(built, len(table), len(hit_rows)))
    return {"path": str(d / "verdicts.csv"), "verdicts": len(table), "takes": sum(r["decision"] == "take" for r in table),
            "hits": len(hit_rows),
            "settled": sum(bool(r["settled"]) for r in table), "closed": sum(r["trade_state"] == "closed" for r in table),
            "versions": {v["label"]: v["verdicts"] for v in vs}}
