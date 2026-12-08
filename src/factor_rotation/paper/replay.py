"""Offline judge replay & A/B harness on Assay's frozen point-in-time pass corpus: `fr replay`.

Every live pass leaves behind its frozen inputs before outcomes occur:
  - `journal/screens/live/<session>-<pass>.json`       what the screen showed
  - `journal/research/agents/<session>-<pass>.json`    every research agent's report + market context
  - `journal/paper/side/<session>.json`                optional side facts (short interest, borrow, revisions)
  - `journal/paper/entries/<session>.json`             exact pass-time price marks for scoring

Because these passes ran after frontier models' training cutoffs, replaying a new judge prompt, conviction
rubric, model, or side-fact injection against these frozen dossiers is leak-free when executed with zero
tools (`--tools ""`, `--no-session-persistence`, `--setting-sources ""`, empty temp cwd).

Everything written by this module stays under `data/replays/<experiment>/` (gitignored); `journal/` is
strictly read-only here. The same `judge_pass()` primitive can later power live parallel shadow judges.
"""

from __future__ import annotations

import concurrent.futures
import csv
import hashlib
import json
import logging
import math
import os
import random
import re
import subprocess
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from statistics import mean, median

import pandas as pd

from .. import bars, journal, meridian, passes, profiles, storage
from ..config import NY
from . import entries, learn, options, proposals, rules, side, spreads, versions

log = logging.getLogger(__name__)

ROOT = profiles.active().replays_path
OUTCOME_CACHE_FILE = "_outcome_cache.json"
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_EFFORT = "medium"
DEFAULT_WORKERS = 12
FAST_WORKERS = 19
DEFAULT_TIMEOUT = 15 * 60
MAX_REPORT_CHARS = 5_000
FAST_REPORT_CHARS = 2_400
MAX_MARKET_CHARS = 10_000
FAST_MARKET_CHARS = 5_000
PASS_ORDER = {s: i for i, s in enumerate(proposals.NEW_PASSES)}

# Known model pretraining knowledge cutoffs (ISO date YYYY-MM-DD). Replaying a model on a pass whose
# session <= its cutoff risks pretraining memorization of future news/outcomes; `select_passes` enforces
# `session > cutoff` whenever a cutoff is known (or passed via `--since`). Add new models here on release.
MODEL_CUTOFFS: dict[str, str] = {
    "claude-fable-5-2": "2026-08-31",
    "claude-sonnet-5-5": "2026-08-31",
    "claude-opus-4-6": "2026-03-31",
    "claude-sonnet-4-6": "2026-03-31",
    "claude-haiku-4-5": "2025-07-31",
}

_SYSTEM_PROMPT = (
    "You are the investment judge for Assay, a US equity swing-trading research book (1 to 10 trading sessions, "
    "benchmarked against the S&P 500). You are running in a strictly offline, point-in-time replay harness with "
    "no tools, no web access, and no files. Base every judgment ONLY on the frozen screen data and research "
    "dossiers provided in the user message. Return ONLY valid JSON matching the requested schema—no prose "
    "before or after the JSON."
)


def _active_system_prompt() -> str:
    if profiles.is_smallcap():
        return _SYSTEM_PROMPT.replace(
            "a US equity swing-trading research book (1 to 10 trading sessions, benchmarked against the S&P 500)",
            "a US small-cap ($250M-$2.5B) equity swing-trading research book (1 to 10 trading sessions, benchmarked against the Russell 2000 / IWM)",
        )
    return _SYSTEM_PROMPT

_SCHEMA_INSTRUCTIONS = """
Output ONLY a single JSON object (no markdown fences or commentary outside JSON) with this exact shape:
{
  "summary": "one concise sentence on the tape and your read",
  "proposals": [
    {
      "candidate": "<exact candidate name from the dossier>",
      "rank": 1,
      "decision": "take",
      "conviction": 3,
      "p_win": 56,
      "reason": "one sentence giving your actual reason",
      "reasoning": {
        "what_changed": "what the screen/tape showed, with numbers",
        "story": "why it moved, with sources/dates from the research",
        "chart": "what the technicals say, for and against",
        "coming": "dated catalysts/events inside the time limit",
        "case_against": "strongest case against and why it did not win"
      },
      "wrong_if": "concrete falsifier inside the time limit (not a price level)",
      "hedge": "<ETF ticker to swap hedge, omit to keep default, or null for outright>",
      "hedge_why": "one sentence on why hedged vs outright beats the alternative",
      "through_earnings": "<REQUIRED only if an earnings report falls inside horizon_days; omit otherwise>",
      "plan": {"horizon_days": 4, "stop": {"spread_pct": -5.5}}
    },
    {
      "candidate": "<exact candidate name from the dossier>",
      "rank": 2,
      "decision": "pass",
      "conviction": 2,
      "p_win": 46,
      "reason": "one sentence giving your actual reason",
      "pass_case": {
        "case_for": "best case for taking it (1-2 sentences)",
        "case_against": "case against (1-2 sentences)",
        "why_not": "why it did not clear the bar (1-2 sentences)"
      }
    }
  ]
}

Hard validation rules (any violation rejects the output):
1. Include EVERY candidate listed in the dossier—exact `candidate` string, no duplicates, no omissions, no invented own ideas.
2. `rank` must be every integer from 1 (best idea) to N (worst idea), with no ties and no gaps.
3. Conviction monotonicity: if candidate A has a better (smaller) `rank` than candidate B, then `conviction(A) >= conviction(B)`.
4. `decision` is `"take"` iff `conviction >= 3`, and `"pass"` iff `conviction` is 1 or 2.
5. `p_win` is an integer from 5 to 95 (percent chance the plan finishes above 0 before costs, stop-outs included).
6. For takes: `plan.horizon_days` is an integer 1..10; `plan.stop.spread_pct` is a negative number between -1 and each candidate's ATR-scaled stop ceiling shown in the dossier (`max_stop_pct`).
7. For takes: include non-empty `reasoning` (all 5 keys), `wrong_if`, and `hedge_why`. If a candidate's `next_earnings` falls inside `horizon_days`, either shorten `horizon_days` or include non-empty `through_earnings`.
8. For passes: include non-empty `pass_case` (`case_for`, `case_against`, `why_not`).
""".strip()

_COMPACT_SCHEMA_INSTRUCTIONS = """
Output ONLY a single compact JSON object (no markdown fences or commentary outside JSON; keep formatting terse):
{
  "summary": "one short sentence on the tape",
  "proposals": [
    {
      "candidate": "<exact candidate name>",
      "rank": 1,
      "decision": "take",
      "conviction": 3,
      "p_win": 56,
      "reason": "one concise sentence",
      "reasoning": {
        "what_changed": "concise numbers",
        "story": "concise catalyst",
        "chart": "concise technicals",
        "coming": "concise dated events",
        "case_against": "concise main counter-risk"
      },
      "wrong_if": "concrete falsifier (not a price level)",
      "hedge": "<ETF ticker, omit for default, or null for outright>",
      "hedge_why": "short sentence on hedge vs outright",
      "through_earnings": "<REQUIRED only if next_earnings falls inside horizon_days; omit otherwise>",
      "plan": {"horizon_days": 4, "stop": {"spread_pct": -5.5}}
    },
    {
      "candidate": "<exact candidate name>",
      "rank": 2,
      "decision": "pass",
      "conviction": 2,
      "p_win": 46,
      "reason": "<=12 words why pass"
    }
  ]
}

Hard rules:
1. Include EVERY candidate from the dossier once (exact `candidate` string, no invented ideas).
2. `rank` is 1..N (best to worst) with higher `conviction` ranked higher; `decision` is "take" iff `conviction >= 3` else "pass".
3. `p_win` is an integer 5..95.
4. Takes ONLY need `reasoning`, `wrong_if`, `hedge_why`, `plan` (`horizon_days` 1..10, `stop.spread_pct` between -1 and candidate's `max_stop_pct`), plus `through_earnings` if earnings fall inside `horizon_days`.
5. Passes MUST omit `pass_case`, `reasoning`, `wrong_if`, `hedge_why`, and `plan`—emit ONLY `candidate`, `rank`, `decision`, `conviction`, `p_win`, and a <=12-word `reason`.
""".strip()

VARIANTS: dict[str, dict] = {
    "v6": {
        "description": "Baseline v6 judging rules mirroring SKILL.md step 8 (conviction 1-5, p_win 5-95, rank 1..N).",
        "include_side": False,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark).

- **Verdict & conviction (1–5):**
  - 1 = no case
  - 2 = a case that doesn't clear the bar
  - 3 = a real but modest edge (standard 1x take: valid trade, meaningful counter-risks still open)
  - 4 = a clearly stronger take sized 1.5x (clear catalyst/driver, clean setup, evidence decisively outweighs the case against)
  - 5 = a rare A+ take sized 2x where the main case against has already been tested and held (or cannot hit before exit); most weeks have none.
  - Take every idea that reaches 3+. Don't inflate a 2 to add a trade, and don't hold a real 3 back.
- **p_win (5–95):** Whole number percent chance the idea finishes positive before costs (takes on your plan; passes on default legs/plan).
- **Hedge:** Default hedge is a starting point, not a recommendation. Choose hedged or outright (`"hedge": null`) and explain why in `hedge_why`.
- **Plan:** Pick `horizon_days` (1–10) and `stop.spread_pct` (-1 to each candidate's `max_stop_pct`). Size shrinks automatically with stop width so planned dollar risk stays constant.
""".strip(),
    },
    "calibrated": {
        "description": "Challenger fixing conviction 4/5 & p_win compression: forces calibrated spread across 3/4/5 and wider p_win.",
        "include_side": False,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark).

Pay special attention to **calibrated conviction and probability spread** (past judges compressed every take into conviction 3 and p_win 53-55%, making risk-scaling useless):
- **Conviction (1–5):**
  - 1 = clearly unattractive / negative expected value (e.g., stretched with no catalyst, broken thesis, or noisy basket move).
  - 2 = plausible story but insufficient edge or uncompensated risk (pass).
  - 3 = valid take (1.0x risk): real catalyst or mispricing, but meaningful counter-risk or weaker hedge fit (`corr < 0.60`).
  - 4 = high-conviction take (1.5x risk): USE THIS actively (expect ~25-40% of takes to be 4s) whenever a concrete, company-specific disclosure/earnings/news catalyst has clear follow-through mechanics AND either a tight hedge (`corr >= 0.60`) or an aligned directional thesis without an imminent binary counter-event.
  - 5 = standout A+ take (2.0x risk): USE THIS (~5-10% of takes) when primary-source evidence is unambiguous, the market is clearly still digesting/repricing, the main bear/bull counter-case is structurally neutralized inside the window, and liquidity/hedge fit are clean.
- **p_win (5–95):** Use the FULL calibrated range—do NOT cluster around 46–54%. Weak passes with negative skew belong in 25–42%; coin-flip passes in 43–52%; standard takes in 52–60%; strong conviction-4/5 takes with clean catalysts in 60–75%.
- **Hedge & Plan:** Prefer high-correlation sector/industry hedges (`corr >= 0.60`) when isolating company-specific news; go outright (`"hedge": null`) when no ETF moves with the stock (`weak`) or the macro/sector trend itself is the trade. Set stops wide enough to sit outside normal daily noise (typically ~1.5x ATR) rather than getting chopped out early.
""".strip(),
    },
    "meridian_v9": {
        "description": "v9 challenger: calibrated rubric + 5 Meridian-validated empirical priors (FCF/dilution, 8-K 3.02 vs 424B5, biotech inversion guard, anti-chase Day-1/tape bar, HY credit stress).",
        "include_side": False,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark).

Pay special attention to **calibrated conviction and probability spread** (past judges compressed every take into conviction 3 and p_win 53-55%, making risk-scaling useless):
- **Conviction (1–5):**
  - 1 = clearly unattractive / negative expected value (e.g., stretched with no catalyst, broken thesis, or noisy basket move).
  - 2 = plausible story but insufficient edge or uncompensated risk (pass).
  - 3 = valid take (1.0x risk): real catalyst or mispricing, but meaningful counter-risk or weaker hedge fit (`corr < 0.60`).
  - 4 = high-conviction take (1.5x risk): USE THIS actively (expect ~25-40% of takes to be 4s) whenever a concrete, company-specific disclosure/earnings/news catalyst has clear follow-through mechanics AND either a tight hedge (`corr >= 0.60`) or an aligned directional thesis without an imminent binary counter-event.
  - 5 = standout A+ take (2.0x risk): USE THIS (~5-10% of takes) when primary-source evidence is unambiguous, the market is clearly still digesting/repricing, the main bear/bull counter-case is structurally neutralized inside the window, and liquidity/hedge fit are clean.
- **p_win (5–95):** Use the FULL calibrated range—do NOT cluster around 46–54%. Weak passes with negative skew belong in 25–42%; coin-flip passes in 43–52%; standard takes in 52–60%; strong conviction-4/5 takes with clean catalysts in 60–75%.
- **Empirical Meridian Priors (apply using the point-in-time Meridian & Credit lines, without overriding strong company-specific earnings/catalyst follow-through):**
  1. **FCF quality & serial dilution:** Positive FCF yield and low share dilution strengthen long theses; heavy serial diluters (`ShrChg >= +15% YoY`) raise the hurdle for longs. Do NOT short stocks solely because of cash burn if they are already deeply oversold at 52-week lows without a fresh negative catalyst.
  2. **Offerings vs. distress:** Non-biotech `8-K 3.02` (unregistered equity sale/private placement), `8-K 4.01/4.02`, `NT`, and `S-3ASR` carry genuine post-open short drift; `424B5/424B3` takedowns mostly price in overnight—treat `424B5` as a **long-trap warning**, NOT a blind post-open short.
  3. **Biotech inversion guard:** Do NOT short biotech/clinical-stage pharma purely on cash burn, short runway, dilution, or `8-K 3.02` PIPEs (raises frequently accompany clinical catalysts and squeeze shorts).
  4. **Credit-stress caution:** When FRED HY OAS widens `>= +15 bp` over 5 sessions, be more selective on speculative longs.
- **Hedge & Plan:** Prefer high-correlation sector/industry hedges (`corr >= 0.60`) when isolating company-specific news; go outright (`"hedge": null`) when no ETF moves with the stock (`weak`) or the macro/sector trend itself is the trade. Set stops wide enough to sit outside normal daily noise (1.5x–2.0x ATR) rather than tight 1.0x ATR whipsaw stops.
""".strip(),
    },
    "calibrated_flat": {
        "description": "v7 desk rubric: calibrated p_win & crisp take/pass bar, NO forced c4 quota (avoids crowded consensus trap), 5d default horizon.",
        "include_side": False,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark).

Focus on **fresh, under-reacted catalysts** while avoiding **crowded consensus traps**:
- **Conviction (1–5) — NO forced c4 quota:**
  - `1` = negative EV / exhausted chase / noisy basket or chart move with no real catalyst (pass).
  - `2` = plausible story, but priced in, weak asymmetry, or uncompensated counter-risk (pass).
  - `3` = core take (1.0x risk): real, under-digested catalyst or mispricing where the market is still repricing. Do NOT pass a good asymmetric setup just because a live bear/bull argument exists—uncertainty is why the edge still exists!
  - `4` = rare high-conviction take (1.5x risk): DO NOT force a quota of 4s; most passes have 0–1. Only use 4 when primary-source evidence is fresh, 60d ATR pctl is NOT elevated (<80%), the 5d pre-run vs hedge is uncrowded, AND intraday flow (`open->close` / `first-30m`) confirms. Beware "spotless consensus favorites" that already ran hard—keep those at 3 or pass.
  - `5` = exceptional A+ (2.0x risk): almost never used.
- **p_win (5–95):** Use the full honest range (25–42% weak passes, 43–51% borderline passes, 52–62% standard takes, 63–72% rare c4 takes).
- **Hedge:** Prefer high-correlation sector/industry hedges (`corr >= 0.60`) to isolate company-specific news; go outright (`"hedge": null`) when no ETF tracks the stock (`weak`) or the sector/macro direction itself is the thesis.
- **Plan:** Default to `horizon_days: 5` (our empirically measured alpha peak; shorten only for imminent earnings or fast mean-reversion fades). Set `stop.spread_pct` cleanly at ~1.25–1.5x ATR (typically -3.5% to -6.0%, never tighter than -2.5%).
""".strip(),
    },
    "side_facts": {
        "description": "Controlled A/B: exact v6 baseline rubric, plus frozen pre-open side facts (short interest, borrow, revisions, ratings, insiders).",
        "include_side": True,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark).

In addition to the screen and web research, each stock dossier includes frozen pre-open positioning & analyst side facts (short interest, days to cover, IBKR borrow fee/shares, 7d/30d estimate revisions, analyst ratings/targets, and 6-month insider dealing). Weigh them alongside the primary story using your own judgment.

- **Verdict & conviction (1–5):**
  - 1 = no case, 2 = doesn't clear the bar, 3 = real modest edge (1x), 4 = clearly stronger take (1.5x), 5 = rare A+ take (2x).
  - Take every idea that reaches 3+.
- **p_win (5–95):** Whole number percent chance the idea finishes positive before costs.
- **Hedge & Plan:** Choose hedged or outright (`"hedge": null`) with `hedge_why`, `horizon_days` (1–10), and `stop.spread_pct` (-1 to `max_stop_pct`).
""".strip(),
    },
    "debate": {
        "description": "Adversarial bull/bear steelman rubric: rejects crowded/unexplained chart moves and demands explicit pre-mortem survival.",
        "include_side": False,
        "rubric": """
Judge every candidate in the dossier for a 1-to-10-session swing trade (S&P 500 benchmark) using a strict adversarial process:

For EVERY candidate, mentally run a two-sided debate before deciding:
1. **Catalyst & mechanism test:** Is there a concrete, verifiable company-specific change (earnings, guidance, filing, contract, product, regulatory/legal event, M&A math) whose repricing is NOT already finished? If it's a pure chart move or basket move with no clear driver, or a takeover rumor already trading near the deal price, default to PASS unless the evidence is overwhelming.
2. **Adversarial pre-mortem:** Assume the trade hits its stop in 2 days. What is the single most likely reason? (e.g., high-beta tape snapback against a weak hedge, imminent macro/retail read inside the window, or a gap-fade that already reversed.) If that failure mode is live inside the horizon and unprotected by the hedge, PASS.
3. **Conviction (1–5) & p_win (5–95):**
   - 1 = clear trap / negative EV; 2 = fails pre-mortem or lacks edge; 3 = passes pre-mortem with modest edge (1x); 4 = passes pre-mortem cleanly with strong catalyst + strong hedge or clear directional alignment (1.5x); 5 = rare A+ asymmetric setup (2x).
   - Calibrate `p_win` honestly across 25–75% rather than clustering at 50%.
4. **Hedge & Plan:** Require a genuinely correlated hedge (`corr >= 0.60`) for pairs; otherwise justify outright (`"hedge": null`) or pass. Give stops enough room (~1.5x ATR up to `max_stop_pct`) so normal volatility doesn't trip them.
""".strip(),
    },
}


def _repo_journal() -> Path:
    return journal.JOURNAL


def _replay_root(root: Path | None = None) -> Path:
    return root or ROOT


def _pass_key(session: str, slot: str) -> tuple[str, int, str]:
    return (session, PASS_ORDER.get(slot, 99), slot)


def list_passes() -> list[dict]:
    """Every pass in the journal that has a live screen, saved agent reports, and entry marks."""
    j = _repo_journal()
    agents_dir = j / "research" / "agents"
    screens_dir = j / "screens" / "live"
    if not agents_dir.exists() or not screens_dir.exists():
        return []

    # Pull settled counts from proposals/entries quickly using learn.outcomes() if proposals exist.
    by_pass_live: dict[tuple[str, str], dict] = {}
    if (j / "paper" / "proposals").exists():
        for p in proposals.every():
            key = (p["session"], p.get("pass") or "")
            rec = by_pass_live.setdefault(key, {"verdicts": 0, "takes": 0, "version": p.get("version")})
            rec["verdicts"] += 1
            if p["decision"] == "take":
                rec["takes"] += 1

    # Check settled counts per pass from dataset/verdicts.csv if present (fast), else None.
    settled_map: dict[tuple[str, str], tuple[int, int]] = {}
    vcsv = j / "dataset" / "verdicts.csv"
    if vcsv.exists():
        try:
            df = pd.read_csv(vcsv, usecols=["session", "pass", "settled"])
            df["settled"] = df["settled"].map({True: True, False: False, "True": True, "False": False})
            for (sess, slot), g in df.groupby(["session", "pass"]):
                settled_map[(str(sess), str(slot))] = (int((g["settled"] == True).sum()), len(g))
        except Exception:  # noqa: BLE001
            pass

    out = []
    for ag_path in sorted(agents_dir.glob("*.json")):
        stem = ag_path.stem
        if "-" not in stem:
            continue
        session, _, slot = stem.rpartition("-")
        sc_path = screens_dir / f"{stem}.json"
        if not sc_path.exists():
            continue
        m = entries.marks(session, slot)
        has_marks = bool(m and m.get("prices"))
        try:
            sc = json.loads(sc_path.read_text())
            ag = json.loads(ag_path.read_text())
        except (OSError, ValueError):
            continue
        cands = [c["name"] for c in sc.get("candidates") or []]
        agents = [a for run in ag.get("runs") or [] for a in run.get("agents") or []]
        covered = len({n for a in agents for n in (a.get("names") or [])} & set(cands))
        live_info = by_pass_live.get((session, slot), {})
        set_n, tot_n = settled_map.get((session, slot), (0, len(cands)))
        out.append({
            "session": session,
            "pass": slot,
            "key": f"{session}-{slot}",
            "version": live_info.get("version") or versions.label(session),
            "candidates": len(cands),
            "covered": covered,
            "agents": len(agents),
            "has_marks": has_marks,
            "live_takes": live_info.get("takes", 0),
            "settled": set_n,
            "settled_frac": round(set_n / tot_n, 2) if tot_n else 0.0,
        })
    return sorted(out, key=lambda r: _pass_key(r["session"], r["pass"]))


def list_experiments(root: Path | None = None) -> list[dict]:
    """Saved replay experiments under data/replays/."""
    r = _replay_root(root)
    if not r.exists():
        return []
    out = []
    for d in sorted(p for p in r.iterdir() if p.is_dir()):
        meta_p = d / "meta.json"
        meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}
        done = sorted((d / "passes").glob("*.json")) if (d / "passes").exists() else []
        ok = 0
        for p in done:
            try:
                if json.loads(p.read_text()).get("ok"):
                    ok += 1
            except (OSError, ValueError):
                pass
        out.append({
            "name": d.name,
            "variant": meta.get("variant"),
            "model": meta.get("model"),
            "effort": meta.get("effort"),
            "include_side": bool(meta.get("include_side")),
            "shuffle": bool(meta.get("shuffle")),
            "passes_ok": ok,
            "passes_total": len(done),
            "created_at": meta.get("created_at"),
        })
    return out


SUMMARY_CARD_MAX_CHARS = 3_000
_SUMMARY_CARD_HEAD = re.compile(r"(?im)^#{1,3}\s+summary\s+card\b[^\n]*\n?")
_NEXT_MAJOR_HEAD = re.compile(r"(?m)^#{1,2}\s+\S")


def _trim(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n\n[... trimmed at {limit:,} chars for replay context ...]"


def extract_judge_report(text: str, limit: int) -> str:
    """Extract the lossless `## Summary Card` from a research agent report when present, else fall back to `_trim`.

    Full reports stay archived verbatim in `journal/research/agents/` for backtesting and posterity, while the
    judge reads the structured top Summary Card without blind mid-report truncation.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    m = _SUMMARY_CARD_HEAD.search(raw)
    if m:
        rest = raw[m.end():]
        nxt = _NEXT_MAJOR_HEAD.search(rest)
        body = rest[:nxt.start()].strip() if nxt else rest.strip()
        if len(body) >= 120:
            card = f"## Summary Card\n{body}"
            return _trim(card, max(limit, SUMMARY_CARD_MAX_CHARS))
    return _trim(raw, limit)


def _format_side_facts(facts: dict) -> str:
    if not facts:
        return ""
    bits = []
    fmt_map = [
        ("short_pct_float", "short % float", lambda x: f"{x * 100:.1f}%"),
        ("short_days_to_cover", "days to cover", lambda x: f"{x:.1f}d"),
        ("short_change", "short chg", lambda x: f"{x * 100:+.1f}%"),
        ("borrow_fee", "IBKR borrow fee", lambda x: f"{x:.2f}%"),
        ("borrow_shares", "IBKR lendable", lambda x: f"{x:,.0f}"),
        ("est_change_30d", "30d EPS rev", lambda x: f"{x * 100:+.1f}%"),
        ("est_change_7d", "7d EPS rev", lambda x: f"{x * 100:+.1f}%"),
        ("est_net_up_30d", "30d net up/down", lambda x: f"{x:+.0f}"),
        ("rating_mean", "rating (1=SB..5=S)", lambda x: f"{x:.2f}"),
        ("target_gap", "target gap", lambda x: f"{x * 100:+.1f}%"),
        ("insider_net_pct_6m", "6m insider net", lambda x: f"{x * 100:+.2f}%"),
        ("insider_buys_6m", "6m insider buys", lambda x: f"{x:.0f}"),
        ("insider_sales_6m", "6m insider sales", lambda x: f"{x:.0f}"),
    ]
    for k, lbl, fn in fmt_map:
        if k in facts and facts[k] is not None:
            try:
                bits.append(f"{lbl}: {fn(facts[k])}")
            except (TypeError, ValueError):
                pass
    return "; ".join(bits)


_DAILY_BAR_CACHE: dict[str, pd.DataFrame | None] = {}


def _load_daily_cached(sym: str) -> pd.DataFrame | None:
    if sym in _DAILY_BAR_CACHE:
        return _DAILY_BAR_CACHE[sym]
    p = Path("data/bars_daily") / f"symbol={sym}.parquet"
    if not p.exists():
        _DAILY_BAR_CACHE[sym] = None
        return None
    try:
        df = pd.read_parquet(p, columns=["date", "open", "high", "low", "close"])
        if df.empty:
            _DAILY_BAR_CACHE[sym] = None
            return None
        df = df.sort_values("date").drop_duplicates("date")
        df["date"] = pd.to_datetime(df["date"]).dt.normalize()
        df = df.set_index("date")
        _DAILY_BAR_CACHE[sym] = df
        return df
    except (OSError, ValueError, KeyError):
        _DAILY_BAR_CACHE[sym] = None
        return None


def _format_regime_facts(sym: str, session: str) -> str:
    """1-line strictly point-in-time 5-year-validated technical regime (uses only bars strictly < session)."""
    df = _load_daily_cached(sym)
    if df is None:
        return ""
    cutoff = pd.Timestamp(session).normalize()
    sub = df[df.index < cutoff]
    if len(sub) < 65:
        return ""
    c = sub["close"].to_numpy(float)
    h = sub["high"].to_numpy(float)
    lo = sub["low"].to_numpy(float)
    if c[-1] <= 0:
        return ""
    prev_c = pd.Series(c).shift(1).to_numpy(float)
    tr = pd.Series(
        [
            max(h[i] - lo[i], abs(h[i] - prev_c[i]), abs(lo[i] - prev_c[i])) if i > 0 else h[i] - lo[i]
            for i in range(len(c))
        ]
    )
    atr14 = tr.rolling(14).mean()
    atr_pct = atr14 / pd.Series(c).replace(0, float("nan"))
    cur_atr = float(atr_pct.iloc[-1])
    if not math.isfinite(cur_atr) or cur_atr <= 0:
        return ""
    win60 = atr_pct.iloc[-60:].dropna()
    pctl = float((win60 <= cur_atr).mean() * 100.0) if len(win60) >= 20 else None

    hi_252 = float(pd.Series(h).iloc[-252:].max())
    dist_52w = (c[-1] / hi_252 - 1.0) * 100.0 if hi_252 > 0 else None
    dist_200 = (c[-1] / float(c[-200:].mean()) - 1.0) * 100.0 if len(c) >= 200 else None
    rets20 = pd.Series(c).pct_change().iloc[-20:].dropna()
    max20 = float(rets20.max() * 100.0) if not rets20.empty else None
    min20 = float(rets20.min() * 100.0) if not rets20.empty else None

    bits = []
    if pctl is not None:
        tag = " (coiled)" if pctl <= 20 else (" (elevated)" if pctl >= 80 else "")
        bits.append(f"60d ATR pctl {pctl:.0f}%{tag}")
    bits.append(f"ATR {cur_atr * 100:.1f}%/d")
    if dist_52w is not None:
        bits.append(f"{dist_52w:+.1f}% from 52w high")
    if dist_200 is not None:
        bits.append(f"{dist_200:+.1f}% vs 200d MA")
    if max20 is not None and min20 is not None:
        bits.append(f"20d extremes {max20:+.1f}%/{min20:+.1f}%")
    return ", ".join(bits)


def _format_micro_facts(f: dict) -> str:
    """Format only the empirically validated point-in-time microstructure features (1 compact line)."""
    if not f:
        return ""
    bits = []
    if f.get("open_to_close_ret") is not None:
        bits.append(f"open->close {f['open_to_close_ret'] * 100:+.1f}%")
    if f.get("first_30m_ret") is not None:
        bits.append(f"first-30m {f['first_30m_ret'] * 100:+.1f}%")
    if f.get("last_hour_vol_share") is not None:
        bits.append(f"final-hr vol {f['last_hour_vol_share'] * 100:.0f}% of day")
    if f.get("afternoon_drift") is not None:
        bits.append(f"pm drift 12-4pm {f['afternoon_drift'] * 100:+.1f}%")
    return ", ".join(bits)


_MARKET_MACRO_SYMS = ("SPY", "QQQ", "IWM", "TLT", "GLD", "USO")
_MARKET_SECTOR_SYMS = ("XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC")
_MARKET_THEME_SYMS = ("SMH", "XBI", "IGV")


def _ret_n(closes, n: int) -> float | None:
    if len(closes) <= n or closes[-1 - n] <= 0:
        return None
    return (float(closes[-1]) / float(closes[-1 - n]) - 1.0) * 100.0


def _format_market_tape(session: str) -> str:
    """Compact strictly point-in-time (< session) macro & 11-sector ETF scorecard from daily bars."""
    cutoff = pd.Timestamp(session).normalize()

    def _stats(sym: str) -> dict | None:
        df = _load_daily_cached(sym)
        if df is None:
            return None
        sub = df[df.index < cutoff]
        if len(sub) < 22:
            return None
        c = sub["close"].to_numpy(float)
        if c[-1] <= 0:
            return None
        above50 = (c[-1] > float(c[-50:].mean())) if len(c) >= 50 else None
        return {
            "sym": sym,
            "last": float(c[-1]),
            "r1": _ret_n(c, 1),
            "r5": _ret_n(c, 5),
            "r20": _ret_n(c, 20),
            "above50": above50,
        }

    macro_parts = []
    for sym in _MARKET_MACRO_SYMS:
        st = _stats(sym)
        if st and st["r1"] is not None and st["r5"] is not None and st["r20"] is not None:
            macro_parts.append(f"{sym} {st['r1']:+.1f}%/1d {st['r5']:+.1f}%/5d {st['r20']:+.1f}%/20d")
    vix = _stats("VIX")
    if vix and vix["r5"] is not None:
        macro_parts.append(f"VIX {vix['last']:.1f} ({vix['r5']:+.0f}%/5d)")

    spy = _stats("SPY")
    spy5 = spy["r5"] if spy and spy["r5"] is not None else 0.0
    secs = [st for sym in _MARKET_SECTOR_SYMS if (st := _stats(sym)) and st["r5"] is not None]
    secs.sort(key=lambda s: s["r5"], reverse=True)
    if not macro_parts and not secs:
        return ""

    lines = ["## Quantitative Market & Sector Tape (Point-in-Time, Strictly < Session)"]
    if macro_parts:
        lines.append(f"- **Macro:** {' | '.join(macro_parts)}")
    if secs:
        green5 = sum(s["r5"] > 0 for s in secs)
        abv50 = sum(bool(s["above50"]) for s in secs if s["above50"] is not None)
        n50 = sum(s["above50"] is not None for s in secs)
        lead = ", ".join(f"{s['sym']} ({s['r5'] - spy5:+.1f}% vs SPY, {s['r5']:+.1f}%/5d)" for s in secs[:4])
        lag = ", ".join(f"{s['sym']} ({s['r5'] - spy5:+.1f}% vs SPY, {s['r5']:+.1f}%/5d)" for s in secs[-4:][::-1])
        lines.append(f"- **Sector breadth (11 SPDRs):** {green5}/{len(secs)} up 5d, {abv50}/{n50} above 50d MA")
        lines.append(f"- **5d Leaders:** {lead}")
        lines.append(f"- **5d Laggards:** {lag}")
    themes = [st for sym in _MARKET_THEME_SYMS if (st := _stats(sym)) and st["r5"] is not None and st["r1"] is not None]
    if themes:
        lines.append(
            "- **Key themes:** "
            + " | ".join(f"{t['sym']} {t['r1']:+.1f}%/1d {t['r5']:+.1f}%/5d" for t in themes)
        )
    return "\n".join(lines)


def _format_peer_facts(sym: str, hedge: str | None, session: str) -> str:
    """1-line strictly point-in-time (< session) stock vs hedge ETF relative-return decomposition."""
    df_s = _load_daily_cached(sym)
    if df_s is None:
        return ""
    cutoff = pd.Timestamp(session).normalize()
    sub_s = df_s[df_s.index < cutoff]
    if len(sub_s) < 22:
        return ""
    cs = sub_s["close"].to_numpy(float)
    r5_s, r20_s = _ret_n(cs, 5), _ret_n(cs, 20)
    if r5_s is None or r20_s is None:
        return ""

    h_sym = hedge or "SPY"
    df_h = _load_daily_cached(h_sym)
    r5_h = r20_h = None
    if df_h is not None:
        sub_h = df_h[df_h.index < cutoff]
        if len(sub_h) >= 22:
            ch = sub_h["close"].to_numpy(float)
            r5_h, r20_h = _ret_n(ch, 5), _ret_n(ch, 20)

    bits = [f"pre-run 5d {r5_s:+.1f}% / 20d {r20_s:+.1f}%"]
    if r5_h is not None and r20_h is not None:
        bits.append(f"vs {h_sym}: {r5_s - r5_h:+.1f}% (5d) / {r20_s - r20_h:+.1f}% (20d)")
        bits.append(f"{h_sym} 5d {r5_h:+.1f}%")
    return ", ".join(bits)


_EDGAR_BACKFILL_CACHE: dict[str, list[dict]] | None = None


def _load_edgar_backfill() -> dict[str, list[dict]]:
    """Load the broadest local EDGAR backfill archive once per process (read-only)."""
    global _EDGAR_BACKFILL_CACHE
    if _EDGAR_BACKFILL_CACHE is not None:
        return _EDGAR_BACKFILL_CACHE
    bdir = Path("data/edgar/backfill")
    by_sym: dict[str, list[dict]] = {}
    if bdir.exists():
        files = sorted(bdir.glob("*.json"), key=lambda p: p.stat().st_size, reverse=True)
        if files:
            try:
                doc = json.loads(files[0].read_text())
                evs = doc.get("events") if isinstance(doc, dict) else doc
                for e in evs or []:
                    sym = e.get("symbol")
                    if sym and e.get("filed"):
                        by_sym.setdefault(sym, []).append(e)
                for ev_list in by_sym.values():
                    ev_list.sort(key=lambda x: x.get("filed") or "", reverse=True)
            except (OSError, ValueError):
                pass
    _EDGAR_BACKFILL_CACHE = by_sym
    return by_sym


def _format_edgar_facts(sym: str, session: str, *, lookback_days: int = 14) -> str:
    """1-line strictly point-in-time (filed < session) structured SEC filing summary."""
    evs = _load_edgar_backfill().get(sym)
    if not evs:
        return ""
    sd = date.fromisoformat(session)
    lo = (sd - pd.Timedelta(days=lookback_days)).isoformat()
    recent = [e for e in evs if lo <= str(e.get("filed") or "") < session]
    if not recent:
        return ""
    bits = []
    for e in recent[:3]:
        setup = e.get("setup") or ""
        filed = e.get("filed") or ""
        items = e.get("items") or []
        if setup == "edgar_insider_buy":
            val = float(e.get("value") or 0)
            ins = int(e.get("insiders") or 1)
            tags = []
            if e.get("c_suite"):
                tags.append("C-suite")
            if ins >= 2:
                tags.append(f"{ins}-insider cluster")
            if e.get("new_position"):
                tags.append("new stake")
            elif e.get("stake_increase_pct") is not None:
                tags.append(f"+{float(e['stake_increase_pct']) * 100:.0f}% stake")
            t_s = f" ({', '.join(tags)})" if tags else ""
            bits.append(f"Form 4 disc BUY ${val/1000:.0f}k{t_s} on {filed}")
        elif setup == "edgar_insider_sale":
            val = float(e.get("value") or 0)
            tag = " C-suite" if e.get("c_suite") else ""
            bits.append(f"Form 4 disc SALE{tag} ${val/1000:.0f}k on {filed}")
        elif setup in ("edgar_8k", "edgar_8k_catalyst", "edgar_earnings"):
            bits.append(f"8-K {','.join(items)} on {filed}")
        elif setup == "edgar_13d":
            bits.append(f"Schedule 13D activist on {filed}")
        elif setup == "edgar_late_filing":
            bits.append(f"Late filing ({','.join(items)}) on {filed}")
        elif setup == "edgar_6k":
            bits.append(f"Form 6-K on {filed}")
    return "; ".join(bits)


def build_dossier_parts(session: str, slot: str, *, include_side: bool = False, include_micro: bool = False,
                        include_regime: bool = False, include_market: bool = True,
                        include_market_tape: bool = False, include_peer: bool = False,
                        include_edgar: bool = False, include_options: bool = False,
                        include_meridian: bool = False, include_meridian_borrow: bool = False, shuffle: bool = False,
                        max_report_chars: int = MAX_REPORT_CHARS, max_market_chars: int = MAX_MARKET_CHARS,
                        single_report: bool = False) -> tuple[str, list[tuple[str, str]], dict]:
    """Build `(shared_header_and_market_md, [(cand_name, cand_block_md), ...], meta)` strictly point-in-time."""
    j = _repo_journal()
    sc_path = j / "screens" / "live" / f"{session}-{slot}.json"
    ag_path = j / "research" / "agents" / f"{session}-{slot}.json"
    if not sc_path.exists():
        raise FileNotFoundError(f"missing frozen live screen: {sc_path}")
    if not ag_path.exists():
        raise FileNotFoundError(f"missing frozen agent reports: {ag_path}")

    screen = json.loads(sc_path.read_text())
    ag_doc = json.loads(ag_path.read_text())
    all_agents = [a for run in ag_doc.get("runs") or [] for a in run.get("agents") or []]
    market_reports = [a.get("report", "") for a in all_agents if not (a.get("names") or []) and a.get("report")]
    by_name: dict[str, list[dict]] = {}
    for a in all_agents:
        for nm in a.get("names") or []:
            by_name.setdefault(nm, []).append(a)

    side_syms: dict[str, dict] = {}
    if include_side:
        sdoc = side.load(date.fromisoformat(session))
        side_syms = (sdoc or {}).get("symbols") or {}

    opt_syms: dict[str, dict] = {}
    if include_options:
        odoc = options.load(date.fromisoformat(session))
        opt_syms = (odoc or {}).get("symbols") or {}

    micro_syms: dict[str, dict] = {}
    if include_micro:
        from . import features
        for base_dir in (features.ROOT, j / "features"):
            mp = base_dir / f"{session}-{slot}.json"
            if mp.exists():
                try:
                    micro_syms = (json.loads(mp.read_text()) or {}).get("features") or {}
                    break
                except (OSError, ValueError):
                    pass

    cands = list(screen.get("candidates") or [])
    if shuffle and len(cands) > 1:
        random.Random(f"replay|{session}|{slot}").shuffle(cands)

    head_lines = [
        f"# Frozen Pass Dossier — Session {session} ({slot} pass)",
        "",
        f"- **Phase:** {screen.get('phase') or 'unknown'} | **Prices at:** {screen.get('prices_at') or screen.get('built_at')}",
        f"- **SPY 1d return:** {screen['spy_ret_1d'] * 100:+.2f}%" if screen.get("spy_ret_1d") is not None else "- **SPY 1d return:** n/a",
        *([f"- **IWM (Russell 2000) 1d return:** {screen['iwm_ret_1d'] * 100:+.2f}%"] if screen.get("iwm_ret_1d") is not None else []),
        f"- **Candidates to judge:** {len(cands)}",
    ]
    if regime := screen.get("regime"):
        head_lines.append(f"- **Market regime:** {' | '.join(regime) if isinstance(regime, list) else regime}")
    if cal := screen.get("calendar_ahead"):
        cal_txt = ", ".join(f"{e.get('event')} ({e.get('sessions_away')}d)" for e in cal[:6])
        head_lines.append(f"- **Calendar ahead:** {cal_txt}")
    if ovn := screen.get("overnight_sweep"):
        if ovn.get("swept") and ovn.get("hedges"):
            hedge_parts: list[str] = []
            for h in ovn["hedges"][:20]:
                if isinstance(h, dict):
                    sym = h.get("symbol") or h.get("name") or "?"
                    spr = h.get("spread")
                    hedge_parts.append(f"{sym} ({spr * 10000:.0f}bp)" if isinstance(spr, (int, float)) else str(sym))
                else:
                    hedge_parts.append(str(h))
            head_lines.append(f"- **Overnight-trading hedge ETFs:** {', '.join(hedge_parts)}")

    if include_market_tape:
        if tape_md := _format_market_tape(session):
            head_lines += ["", tape_md]

    pass_as_of = screen.get("prices_at") or screen.get("built_at") or session
    if include_meridian:
        if credit_md := meridian.format_credit_markdown(pass_as_of):
            head_lines += ["", credit_md]

    if include_market and market_reports:
        head_lines += ["", "## Market Context (Frozen Research Agent)"]
        m_reps = sorted(market_reports, key=len, reverse=True)[: (1 if single_report else 2)]
        budget = max_market_chars
        for idx, rep in enumerate(m_reps, 1):
            chunk = _trim(rep, budget // max(len(m_reps), 1))
            if len(m_reps) > 1:
                head_lines.append(f"\n### Market Report {idx}")
            head_lines.append(chunk)

    header_md = "\n".join(head_lines)
    cand_blocks: list[tuple[str, str]] = []
    covered = 0
    for idx, c in enumerate(cands, 1):
        name = c["name"]
        nums = c.get("numbers") or {}
        daily_move = nums.get("atr_pct") if c.get("kind") in ("stock", "etf") else nums.get("sd_20d")
        max_stop = rules.max_stop_pct(daily_move)
        def_plan = rules.default_plan(c)
        sides = rules._sides(c)
        legs_txt = (f"long {', '.join(sides[0]) or 'none'} / short {', '.join(sides[1]) or 'none'}"
                    if sides else "none")
        fit = c.get("hedge_fit") or {}
        hedge_txt = c.get("hedge") or "none"
        if fit.get("corr_60d") is not None:
            hedge_txt += f" (corr {fit['corr_60d']:+.2f}, beta {fit.get('beta_60d', 0):.2f}{', WEAK' if fit.get('weak') else ''})"
        nxt = c.get("next_earnings")
        earn_txt = (f"{nxt['date']} {nxt['when']} ({nxt['sessions_away']} sessions away)"
                    if isinstance(nxt, dict) and nxt.get("date") else "none within window")

        clines = [
            f"### {idx}. `{name}` ({c.get('kind', 'stock')} | {c.get('setup')} | direction: {c.get('direction')})",
            f"- **Default legs:** {legs_txt} | **Default hedge:** {hedge_txt}",
            f"- **Default plan:** {def_plan['horizon_days']}d, stop {def_plan['stop']['spread_pct']:g}% | **Allowed stop range:** -1% to -{max_stop:g}%",
            f"- **Screen trigger:** {c.get('why') or ''}",
            f"- **Chart:** {c.get('chart') or ''}",
            f"- **Next earnings:** {earn_txt}",
        ]
        if c.get("overnight_note"):
            clines.append(f"- **Overnight quote:** {c['overnight_note']}")
        if c.get("biotech"):
            clines.append("- **Small-cap sector tag:** biotech (elevated binary trial/FDA gap risk)")
        if c.get("smallcap_warning"):
            clines.append(f"- **Small-cap base-rate warning:** {c['smallcap_warning']}")
        if c.get("members"):
            clines.append(f"- **Basket members:** {', '.join(c['members'])}")
        if c.get("also"):
            clines.append(f"- **Also triggered:** {', '.join(c['also'])}")

        if include_side:
            s_names = c.get("members") if c.get("kind") == "basket" else ([name] if c.get("kind") == "stock" else [])
            s_bits = []
            for sn in s_names or []:
                f = (side_syms.get(sn) or {}).get("facts")
                if f and (txt := _format_side_facts(f)):
                    s_bits.append(f"{sn}: {txt}" if len(s_names) > 1 else txt)
            if s_bits:
                clines.append(f"- **Pre-open side facts:** {' | '.join(s_bits)}")

        if include_micro and name in micro_syms:
            if mtxt := _format_micro_facts(micro_syms[name]):
                clines.append(f"- **Intraday microstructure (point-in-time):** {mtxt}")

        if include_regime and c.get("kind") in ("stock", "etf", None):
            if rtxt := _format_regime_facts(name, session):
                clines.append(f"- **5y-validated regime (point-in-time):** {rtxt}")

        if include_peer and c.get("kind") in ("stock", "etf", None):
            if ptxt := _format_peer_facts(name, c.get("hedge"), session):
                clines.append(f"- **Peer/hedge relative run (point-in-time):** {ptxt}")

        if include_edgar and c.get("kind") in ("stock", None):
            if etxt := _format_edgar_facts(name, session):
                clines.append(f"- **Structured SEC filings (last 14d, point-in-time):** {etxt}")

        if include_options and name in opt_syms:
            of = (opt_syms.get(name) or {}).get("facts")
            if of and (otxt := options.format_options_line(of)):
                clines.append(f"- **Options IV & flow (point-in-time):** {otxt}")

        if include_meridian and c.get("kind") in ("stock", None):
            if m_card := meridian.format_primary_card_line(name, pass_as_of):
                clines.append(f"- **Meridian SEC financials & dilution (point-in-time):** {m_card}")
        if include_meridian_borrow and c.get("kind") in ("stock", None):
            if b_line := meridian.format_borrow_line(name, pass_as_of):
                clines.append(f"- **Meridian IBKR borrow velocity (shadow PIT):** {b_line}")

        reps = by_name.get(name) or []
        if reps:
            covered += 1
            if single_report:
                chosen_reps = [max(reps, key=lambda a: len(a.get("report") or ""))]
            else:
                chosen_reps = reps[:2]
            per_cap = max(800, max_report_chars // len(chosen_reps))
            for r_i, a in enumerate(chosen_reps, 1):
                tag = f"Research Agent {r_i}" if len(chosen_reps) > 1 else "Research Agent Report"
                clines.append(f"\n#### {tag} (`{a.get('model') or 'sonnet'}`)")
                clines.append(extract_judge_report(a.get("report") or "", per_cap))
        else:
            clines.append("\n#### Research Agent Report\n_No saved agent report for this candidate._")

        cand_blocks.append((name, "\n".join(clines)))

    total_chars = len(header_md) + sum(len(b) + 2 for _, b in cand_blocks) + 16
    meta = {
        "session": session,
        "pass": slot,
        "candidates": [c["name"] for c in cands],
        "count": len(cands),
        "covered": covered,
        "market_reports": len(market_reports),
        "include_side": include_side,
        "include_micro": include_micro,
        "include_regime": include_regime,
        "include_market": include_market,
        "include_market_tape": include_market_tape,
        "include_peer": include_peer,
        "include_edgar": include_edgar,
        "include_options": include_options,
        "include_meridian": include_meridian,
        "shuffle": shuffle,
        "single_report": single_report,
        "max_report_chars": max_report_chars,
        "chars": total_chars,
    }
    return header_md, cand_blocks, meta


def build_dossier(session: str, slot: str, *, include_side: bool = False, include_micro: bool = False,
                  include_regime: bool = False, include_market: bool = True,
                  include_market_tape: bool = False, include_peer: bool = False,
                  include_edgar: bool = False, include_options: bool = False,
                  include_meridian: bool = False, shuffle: bool = False,
                  max_report_chars: int = MAX_REPORT_CHARS, max_market_chars: int = MAX_MARKET_CHARS,
                  single_report: bool = False) -> tuple[str, dict]:
    """Assemble a strictly leak-free, point-in-time markdown dossier for `(session, slot)` from frozen files."""
    header_md, cand_blocks, meta = build_dossier_parts(
        session, slot,
        include_side=include_side, include_micro=include_micro, include_regime=include_regime,
        include_market=include_market, include_market_tape=include_market_tape,
        include_peer=include_peer, include_edgar=include_edgar, include_options=include_options,
        include_meridian=include_meridian, shuffle=shuffle, max_report_chars=max_report_chars,
        max_market_chars=max_market_chars, single_report=single_report,
    )
    parts = [header_md, "", "## Candidates"]
    for _, block in cand_blocks:
        parts += ["", block]
    dossier = "\n".join(parts) + "\n"
    meta["chars"] = len(dossier)
    return dossier, meta


def _extract_json(text: str) -> dict:
    """Parse JSON from model output, tolerating fenced ```json ... ``` blocks or trailing prose/JSON."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    # Scan for valid JSON objects via raw_decode (handles trailing remarks or a stray second JSON block).
    dec = json.JSONDecoder()
    first_dict: dict | None = None
    pos = 0
    while True:
        start = raw.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = dec.raw_decode(raw, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            if "proposals" in obj:
                return obj
            if first_dict is None:
                first_dict = obj
        pos = max(end, start + 1)
    if first_dict is not None:
        return first_dict
    raise ValueError(f"could not parse JSON object from judge reply ({raw[:160]!r})")


def _normalize_raw_item(raw: dict, cands: dict, *, compact: bool = False, auto_repair: bool = True,
                        session: date | None = None, slot: str | None = None) -> dict:
    """Clean harmless formatting glitches (float p_win, stop clamping, compact pass_case) before strict validation."""
    item = dict(raw)
    if auto_repair and item.get("p_win") is not None:
        try:
            item["p_win"] = max(5, min(95, int(round(float(item["p_win"])))))
        except (TypeError, ValueError):
            pass
    dec = str(item.get("decision") or "").lower().strip()
    if dec == "pass":
        if compact or auto_repair:
            pc = item.get("pass_case") if isinstance(item.get("pass_case"), dict) else {}
            why = str(item.get("reason") or "below bar").strip() or "below bar"
            item["pass_case"] = {
                "case_for": str(pc.get("case_for") or "compact").strip() or "compact",
                "case_against": str(pc.get("case_against") or why).strip() or why,
                "why_not": str(pc.get("why_not") or why).strip() or why,
            }
            if compact:
                for k in ("reasoning", "wrong_if", "hedge", "hedge_why", "plan", "through_earnings"):
                    item.pop(k, None)
    elif dec == "take" and auto_repair:
        nm = item.get("candidate")
        if nm in cands:
            c = cands[nm][1]
            if "hedge" in item:
                hv = item["hedge"]
                if isinstance(hv, str) and hv.strip().lower() in ("", "none", "null", "outright"):
                    item["hedge"] = None
                if c.get("kind") in ("basket", "factor") and not item["hedge"]:
                    item.pop("hedge", None)
            if isinstance(item.get("plan"), dict):
                plan = dict(item["plan"])
                if "horizon_days" in plan and plan["horizon_days"] is not None:
                    try:
                        plan["horizon_days"] = max(1, min(10, int(round(float(plan["horizon_days"])))))
                    except (TypeError, ValueError):
                        pass
                if isinstance(plan.get("stop"), dict) and plan["stop"].get("spread_pct") is not None:
                    try:
                        sp = float(plan["stop"]["spread_pct"])
                        if sp > 0:
                            sp = -sp
                        nums = c.get("numbers") or {}
                        dm = nums.get("atr_pct") if c.get("kind") in ("stock", "etf") else nums.get("sd_20d")
                        cap = rules.max_stop_pct(dm)
                        sp = max(-float(cap), min(-1.0, round(sp, 2)))
                        plan["stop"] = {**plan["stop"], "spread_pct": sp}
                    except (TypeError, ValueError):
                        pass
                item["plan"] = plan
                hor = 0
                try:
                    hor = int(plan.get("horizon_days") or 0)
                except (TypeError, ValueError):
                    hor = 0
                if hor > 0 and not item.get("through_earnings"):
                    nxt = c.get("next_earnings")
                    spans = False
                    if isinstance(nxt, dict) and nxt.get("sessions_away") is not None:
                        try:
                            spans = int(nxt["sessions_away"]) <= hor
                        except (TypeError, ValueError):
                            pass
                    if not spans and session is not None:
                        sides = rules._sides(c)
                        legs = list(sides[0]) + list(sides[1]) if sides else ([nm] if c.get("kind") == "stock" else [])
                        if proposals.reports_inside(legs, session, hor, kind=slot):
                            spans = True
                    if spans:
                        item["through_earnings"] = "replay: auto-noted (horizon spans earnings)"
    return item


def _validate_draft(raw_draft: dict, session_str: str, slot: str, screen: dict, *,
                    compact: bool = False, auto_repair: bool = True) -> list[dict]:
    """Validate a replayed judge draft with proposals._proposal() + rank rules (with optional safe auto-repair)."""
    session = date.fromisoformat(session_str)
    cands = {c["name"]: (i, c) for i, c in enumerate(screen.get("candidates") or [], 1)}
    raws = raw_draft.get("proposals")
    if not isinstance(raws, list) or not raws:
        raise ValueError("draft must contain a non-empty 'proposals' list")
    if auto_repair:
        raws = [r for r in raws if isinstance(r, dict) and r.get("candidate") in cands]
    cleaned = [
        _normalize_raw_item(r, cands, compact=compact, auto_repair=auto_repair, session=session, slot=slot)
        for r in raws
    ]
    if auto_repair:
        # Preserve model's within-tier ordering while preventing trivial rank ties/gaps or monotonicity rejections.
        orig_ranks = []
        for idx, r in enumerate(cleaned, 1):
            try:
                orig_ranks.append(float(r.get("rank", idx)))
            except (TypeError, ValueError):
                orig_ranks.append(float(idx))
        order_idx = sorted(
            range(len(cleaned)),
            key=lambda i: (
                0 if str(cleaned[i].get("decision") or "").lower() == "take" else 1,
                -(int(cleaned[i].get("conviction") or 0) if str(cleaned[i].get("conviction") or "").lstrip("-").isdigit() else 0),
                orig_ranks[i],
                i,
            ),
        )
        cleaned = [{**cleaned[i], "rank": rk} for rk, i in enumerate(order_idx, 1)]
    ranks = proposals._ranks(cleaned)
    out = []
    seen = set()
    for raw, rank in zip(cleaned, ranks):
        if not raw.get("candidate"):
            raise ValueError("replay drafts must judge only screen candidates (each item needs 'candidate')")
        p = {**proposals._proposal(raw, session, screen, cands, kind=slot),
             "session": session_str, "pass": slot, "rank": rank, "ranked": len(cleaned)}
        if p["name"] in seen:
            raise ValueError(f"{p['name']} appears twice in replay draft")
        seen.add(p["name"])
        out.append(p)
    order = sorted(out, key=lambda p: p["rank"])
    for a, b in zip(order, order[1:]):
        if b["conviction"] > a["conviction"]:
            raise ValueError(
                f"{b['name']} is ranked {b['rank']} with conviction {b['conviction']}, below {a['name']} "
                f"at rank {a['rank']} with conviction {a['conviction']}: higher conviction must rank higher"
            )
    if missing := [nm for nm in cands if nm not in seen]:
        raise ValueError(f"missing {len(missing)} candidate(s): {', '.join(missing)}")
    for k, p in enumerate(out, 1):
        p["id"] = f"{session_str}-{slot}-R{k:02d}"
    return out


def _is_transient_rate_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(tok in low for tok in ("429", "rate limit", "rate_limit", "overloaded", "529", "capacity", "temporarily unavailable"))


def _claude_runner(prompt: str, *, model: str, effort: str, timeout: int, api_key: str | None = None) -> dict:
    """Run Claude Code headless with zero tools, zero disk access, zero session persistence, and 429 backoff.

    When `api_key` is provided, authenticates with `ANTHROPIC_API_KEY` (Console API credits) and strips OAuth;
    otherwise uses `FR_CLAUDE_TOKEN` (OAuth).
    """
    exe = passes.binary()
    if not exe:
        raise RuntimeError("Claude Code binary not found")
    strip = {"CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT"}
    if api_key:
        strip.add("CLAUDE_CODE_OAUTH_TOKEN")
        env = {k: v for k, v in os.environ.items() if k not in strip}
        env["ANTHROPIC_API_KEY"] = api_key
    else:
        token = os.environ.get("FR_CLAUDE_TOKEN")
        if not token:
            raise RuntimeError("FR_CLAUDE_TOKEN is not set in .env")
        env = {k: v for k, v in os.environ.items() if k not in strip}
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    cmd = [
        exe, "-p",
        "--model", model,
        "--effort", effort,
        "--output-format", "json",
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-turns", "1",
        "--permission-mode", "dontAsk",
        "--system-prompt", _active_system_prompt(),
    ]
    last_err = None
    for backoff_i, wait_s in enumerate((0, 6, 18, 36)):
        if wait_s:
            time.sleep(wait_s + random.uniform(0, 3))
        with tempfile.TemporaryDirectory(prefix="fr-replay-") as empty_dir:
            done = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, env=env, cwd=empty_dir)
        if done.returncode != 0 and not done.stdout.strip():
            err_msg = f"claude exited {done.returncode}: {done.stderr[-300:].strip()}"
            if backoff_i < 3 and _is_transient_rate_error(err_msg):
                last_err = err_msg
                continue
            raise RuntimeError(err_msg)
        reply = json.loads(done.stdout)
        if reply.get("is_error"):
            err_msg = f"claude returned error: {str(reply.get('result'))[:250]}"
            if backoff_i < 3 and _is_transient_rate_error(err_msg):
                last_err = err_msg
                continue
            raise RuntimeError(err_msg)
        if int(reply.get("num_turns") or 1) > 1:
            raise RuntimeError(f"hermetic replay violation: claude executed {reply.get('num_turns')} turns (tools must be disabled)")
        usage = reply.get("usage") or {}
        return {
            "text": reply.get("result") or "",
            "cost_usd": reply.get("total_cost_usd"),
            "usage": usage,
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cache_create_tokens": usage.get("cache_creation_input_tokens"),
            "duration_ms": reply.get("duration_api_ms") or reply.get("duration_ms"),
        }
    raise RuntimeError(last_err or "claude runner exhausted rate-limit retries")


def resolve_variant(variant: str = "v6", prompt_file: Path | None = None,
                    include_side: bool | None = None) -> tuple[str, bool, str]:
    """Return (rubric_text, include_side_bool, label)."""
    if prompt_file is not None:
        text = Path(prompt_file).read_text().strip()
        if not text:
            raise ValueError(f"prompt file is empty: {prompt_file}")
        return text, bool(include_side), f"file:{Path(prompt_file).name}"
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; choose one of {', '.join(VARIANTS)}")
    spec = VARIANTS[variant]
    use_side = spec["include_side"] if include_side is None else bool(include_side)
    return spec["rubric"], use_side, variant


_STAGE1_SCHEMA = """
Output ONLY a single JSON object (no markdown fences or prose) evaluating ONLY the candidates listed in THIS batch:
{
  "evaluations": [
    {
      "candidate": "<exact candidate name>",
      "decision": "take",
      "conviction": 3,
      "p_win": 58,
      "reason": "one crisp sentence explaining the verdict",
      "card": "2 concise sentences: (1) core catalyst + technical/micro setup, (2) main risk or why pass/take",
      "reasoning": {
        "what_changed": "concise numbers",
        "story": "concise catalyst",
        "chart": "concise technicals",
        "coming": "concise dated events",
        "case_against": "concise main counter-risk"
      },
      "wrong_if": "concrete falsifier (not a price level)",
      "hedge": "<ETF ticker, omit for default, or null for outright>",
      "hedge_why": "short sentence on hedge vs outright",
      "through_earnings": "<REQUIRED only if next_earnings falls inside horizon_days; omit otherwise>",
      "plan": {"horizon_days": 4, "stop": {"spread_pct": -5.5}}
    }
  ]
}
Hard rules:
1. Evaluate EVERY candidate in this batch exactly once (exact `candidate` string, no omissions, no extras).
2. `decision` is `"take"` iff `conviction >= 3` else `"pass"`. `p_win` is integer 5..95.
3. Always include `card` (2 crisp sentences for cross-pass ranking).
4. Only takes need `reasoning`, `wrong_if`, `hedge_why`, `plan`, and optional `through_earnings`; passes may omit them.
""".strip()

_STAGE2_SCHEMA = """
You are Stage 2 (Cross-Pass Ranker & Portfolio Deduplicator). Every candidate was already evaluated independently in Stage 1 with zero context rot or list-order bias.
Review ALL Stage-1 summary cards side-by-side to:
1. Assign strict unique ranks `1` (best) to `N` (worst), with higher `conviction` strictly ranked above lower `conviction`.
2. Downgrade overlapping/duplicate bets (keep the single cleanest expression of a theme; pass redundant clones).
3. Keep strong Stage-1 takes and passes intact unless cross-pass comparison reveals a clear reason to adjust borderline `conviction`, `p_win`, or `decision`.

Output ONLY a single JSON object (no markdown fences or prose):
{
  "summary": "one concise sentence on the tape and your final read",
  "proposals": [
    {"candidate": "<exact candidate name>", "rank": 1, "decision": "take", "conviction": 4, "p_win": 64, "reason": "concise final reason"}
  ]
}
Hard rules: include EVERY candidate once, unique `rank` 1..N monotonic with `conviction`, `decision` == "take" iff `conviction >= 3`, integer `p_win` 5..95.
""".strip()


def _renumber_chunk_blocks(blocks: list[tuple[str, str]]) -> str:
    """Renumber candidate markdown headers to 1..K within a chunk so global screen position never leaks."""
    out = []
    for i, (_, blk) in enumerate(blocks, 1):
        out.append(re.sub(r"^### \d+\.", f"### {i}.", blk, count=1))
    return "\n\n".join(out)


def _judge_pass_chunked(session: str, slot: str, *, rubric: str, chunk_size: int,
                        model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
                        stage2_model: str | None = None, stage2_effort: str | None = None,
                        include_side: bool = False, include_micro: bool = False, include_regime: bool = False,
                        include_market: bool = True, include_market_tape: bool = False,
                        include_peer: bool = False, include_edgar: bool = False, include_options: bool = False,
                        include_meridian: bool = False, include_meridian_borrow: bool = False, shuffle: bool = False, compact: bool = True,
                        single_report: bool = True, max_report_chars: int = MAX_REPORT_CHARS,
                        max_market_chars: int = MAX_MARKET_CHARS, auto_repair: bool = True,
                        timeout: int = DEFAULT_TIMEOUT, runner=None) -> dict:
    """Two-stage Map-Reduce offline judge (supports Asymmetric Desk: e.g. Sonnet Stage 1 -> Fable Stage 2 PM):
      Stage 1 (Map): evaluate candidates in small chunks of `chunk_size` (shared market+rubric prefix for KV cache).
      Stage 2 (Reduce): rank all Stage-1 cards deterministically (sorted by Stage-1 conviction/p_win/name) using
      `stage2_model` / `stage2_effort` (defaults to Stage-1 model/effort) to eliminate long-context rot and order bias.
    """
    t0 = time.monotonic()
    s2_model = stage2_model or model
    s2_effort = stage2_effort or effort
    j = _repo_journal()
    screen = json.loads((j / "screens" / "live" / f"{session}-{slot}.json").read_text())
    header_md, cand_blocks, dmeta = build_dossier_parts(
        session, slot,
        include_side=include_side, include_micro=include_micro, include_regime=include_regime,
        include_market=include_market, include_market_tape=include_market_tape,
        include_peer=include_peer, include_edgar=include_edgar, include_options=include_options,
        include_meridian=include_meridian, shuffle=shuffle, max_report_chars=max_report_chars,
        max_market_chars=max_market_chars, single_report=single_report,
    )
    dmeta["chunk_size"] = chunk_size
    if stage2_model:
        dmeta["stage2_model"] = s2_model
        dmeta["stage2_effort"] = s2_effort
    call = runner or _claude_runner
    cand_by_name = {c["name"]: c for c in screen.get("candidates") or []}

    # Shared Stage-1 prefix placed FIRST so chunks 2..M get Anthropic KV prompt-cache hits.
    s1_prefix = (
        f"{header_md}\n\n---\n\n## Judging Instructions (Stage 1: Independent Batch)\n\n"
        f"{rubric}\n\n{_STAGE1_SCHEMA}\n\n---\n\n## Candidates in This Batch\n\n"
    )
    chunks = [cand_blocks[i:i + chunk_size] for i in range(0, len(cand_blocks), chunk_size)]

    def _eval_chunk(batch: list[tuple[str, str]]) -> tuple[dict[str, dict], float, int, int]:
        expected = [nm for nm, _ in batch]
        prompt = s1_prefix + _renumber_chunk_blocks(batch)
        cost, cr, cc = 0.0, 0, 0
        last_e: Exception | None = None
        for attempt in (1, 2):
            try:
                resp = call(prompt, model=model, effort=effort, timeout=timeout)
                cost += float(resp.get("cost_usd") or 0.0)
                cr += int(resp.get("cache_read_tokens") or 0)
                cc += int(resp.get("cache_create_tokens") or 0)
                raw = _extract_json(resp.get("text") or "")
                evs = raw.get("evaluations") or raw.get("proposals")
                if not isinstance(evs, list):
                    raise ValueError("missing 'evaluations' list")
                by_nm = {}
                for item in evs:
                    if isinstance(item, dict) and item.get("candidate") in cand_by_name:
                        by_nm[item["candidate"]] = item
                missing = [nm for nm in expected if nm not in by_nm]
                if missing:
                    raise ValueError(f"missing candidates in batch: {missing}")
                return by_nm, cost, cr, cc
            except Exception as e:  # noqa: BLE001
                last_e = e
                if attempt == 1:
                    prompt = (
                        f"{s1_prefix}{_renumber_chunk_blocks(batch)}\n\n"
                        f"Your previous reply failed ({e}). Return ONLY valid JSON with 'evaluations' covering every candidate: {expected}"
                    )
        raise RuntimeError(f"stage1 chunk {expected} failed: {last_e}")

    stage1_by_name: dict[str, dict] = {}
    total_cost = 0.0
    cache_read = 0
    cache_create = 0

    try:
        if chunks:
            # Warm KV cache on chunk 0 first, then fan out remaining chunks in parallel.
            res0, c0, r0, cr0 = _eval_chunk(chunks[0])
            stage1_by_name.update(res0)
            total_cost += c0
            cache_read += r0
            cache_create += cr0
            if len(chunks) > 1:
                w = min(8, len(chunks) - 1)
                with concurrent.futures.ThreadPoolExecutor(max_workers=w) as ex:
                    futs = [ex.submit(_eval_chunk, ch) for ch in chunks[1:]]
                    for fut in concurrent.futures.as_completed(futs):
                        r_map, c_i, r_i, cr_i = fut.result()
                        stage1_by_name.update(r_map)
                        total_cost += c_i
                        cache_read += r_i
                        cache_create += cr_i

        # Stage 2: sort cards deterministically by Stage-1 quality (NOT screen index!) so ranking is order-invariant.
        ordered_names = sorted(
            [nm for nm, _ in cand_blocks],
            key=lambda nm: (
                -int(stage1_by_name[nm].get("conviction") or 1),
                -int(round(float(stage1_by_name[nm].get("p_win") or 50))),
                nm,
            ),
        )
        card_lines = []
        for idx, nm in enumerate(ordered_names, 1):
            ev = stage1_by_name[nm]
            c = cand_by_name[nm]
            plan = ev.get("plan") or rules.default_plan(c)
            card_txt = str(ev.get("card") or ev.get("reason") or "").strip()
            card_lines.append(
                f"{idx}. `{nm}` ({c.get('kind', 'stock')} | {c.get('setup')} | {c.get('direction')}) — "
                f"Stage1: **{ev.get('decision', 'pass')} c{ev.get('conviction', 2)} p_win={ev.get('p_win', 50)}%** "
                f"(hedge={ev.get('hedge', c.get('hedge'))}, {plan.get('horizon_days', 4)}d)\n"
                f"   Card: {card_txt}"
            )
        short_head = _trim(header_md, 3_200)
        s2_prompt = (
            f"{short_head}\n\n---\n\n## Stage-1 Candidate Cards ({len(ordered_names)} candidates, sorted by Stage-1 score)\n\n"
            + "\n".join(card_lines)
            + f"\n\n---\n\n{_STAGE2_SCHEMA}"
        )

        last_err: Exception | None = None
        for attempt in (1, 2):
            try:
                resp2 = call(s2_prompt, model=s2_model, effort=s2_effort, timeout=timeout)
                total_cost += float(resp2.get("cost_usd") or 0.0)
                cache_read += int(resp2.get("cache_read_tokens") or 0)
                cache_create += int(resp2.get("cache_create_tokens") or 0)
                raw2 = _extract_json(resp2.get("text") or "")
                props2 = raw2.get("proposals")
                if not isinstance(props2, list):
                    raise ValueError("stage2 missing 'proposals' list")
                merged_props = []
                for p2 in props2:
                    if not isinstance(p2, dict) or p2.get("candidate") not in cand_by_name:
                        continue
                    nm = p2["candidate"]
                    ev1 = stage1_by_name.get(nm) or {}
                    c = cand_by_name[nm]
                    m = dict(p2)
                    conv = int(m.get("conviction") or ev1.get("conviction") or 2)
                    m["conviction"] = conv
                    m["decision"] = "take" if conv >= 3 else "pass"
                    if m["decision"] == "take":
                        # Merge Stage-1 detailed plan/reasoning/hedge/wrong_if safely (preserve explicit hedge=None for outright!)
                        for fld in ("reasoning", "wrong_if", "hedge", "hedge_why", "plan", "through_earnings"):
                            if fld not in m and fld in ev1 and (fld == "hedge" or ev1[fld] is not None):
                                m[fld] = ev1[fld]
                        card_fallback = str(ev1.get("card") or m.get("reason") or "Stage-1 thesis")
                        if not isinstance(m.get("reasoning"), dict):
                            m["reasoning"] = {
                                "what_changed": str(c.get("why") or card_fallback)[:200],
                                "story": card_fallback[:240],
                                "chart": str(c.get("chart") or "see screen")[:200],
                                "coming": "see next_earnings/calendar",
                                "case_against": "standard tape and catalyst execution risk",
                            }
                        if not m.get("wrong_if"):
                            m["wrong_if"] = "Core catalyst thesis is contradicted by subsequent company or peer news."
                        if not m.get("hedge_why"):
                            m["hedge_why"] = f"Default hedge ({c.get('hedge') or 'none'}) isolates idiosyncratic move."
                        if not isinstance(m.get("plan"), dict):
                            m["plan"] = rules.default_plan(c)
                    merged_props.append(m)
                merged_raw = {"summary": str(raw2.get("summary") or ""), "proposals": merged_props}
                validated = _validate_draft(merged_raw, session, slot, screen, compact=compact, auto_repair=auto_repair)
                return {
                    "ok": True,
                    "session": session,
                    "pass": slot,
                    "model": model,
                    "effort": effort,
                    "stage2_model": s2_model if stage2_model else None,
                    "stage2_effort": s2_effort if stage2_effort else None,
                    "compact": compact,
                    "single_report": single_report,
                    "chunk_size": chunk_size,
                    "attempts": attempt,
                    "minutes": round((time.monotonic() - t0) / 60, 2),
                    "seconds": round(time.monotonic() - t0, 1),
                    "cost_usd": round(total_cost, 4) if total_cost else None,
                    "cache_read_tokens": cache_read or None,
                    "cache_create_tokens": cache_create or None,
                    "dossier": dmeta,
                    "summary": merged_raw["summary"],
                    "proposals": validated,
                    "at": datetime.now(NY).isoformat(timespec="seconds"),
                }
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt == 1:
                    s2_prompt += (
                        f"\n\nYour previous Stage-2 reply failed ({e}). Return ONLY valid JSON with all "
                        f"{len(ordered_names)} candidates ranked 1..{len(ordered_names)}."
                    )
        raise RuntimeError(f"stage2 failed: {last_err}")
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "session": session,
            "pass": slot,
            "model": model,
            "effort": effort,
            "chunk_size": chunk_size,
            "minutes": round((time.monotonic() - t0) / 60, 2),
            "seconds": round(time.monotonic() - t0, 1),
            "cost_usd": round(total_cost, 4) if total_cost else None,
            "dossier": dmeta,
            "error": f"{type(e).__name__}: {e}",
            "at": datetime.now(NY).isoformat(timespec="seconds"),
        }


def judge_pass(session: str, slot: str, *, rubric: str, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
               stage2_model: str | None = None, stage2_effort: str | None = None,
               include_side: bool = False, include_micro: bool = False, include_regime: bool = False,
               include_market: bool = True, include_market_tape: bool = False,
               include_peer: bool = False, include_edgar: bool = False, include_options: bool = False,
               include_meridian: bool = False, shuffle: bool = False, compact: bool = False,
               single_report: bool = False, max_report_chars: int = MAX_REPORT_CHARS,
               max_market_chars: int = MAX_MARKET_CHARS, chunk_size: int | None = None,
               auto_repair: bool = True, timeout: int = DEFAULT_TIMEOUT, runner=None) -> dict:
    """Judge one frozen pass completely offline, with cache-friendly prefix ordering and 1 validation-fix retry.

    Prompt layout puts the immutable frozen dossier FIRST and the variant rubric LAST so back-to-back
    variants on the same pass get Anthropic prompt-cache hits on the full dossier prefix.
    When `chunk_size` (> 0) is set, runs 2-stage Map-Reduce judging to eliminate long-context rot.
    """
    if chunk_size and chunk_size > 0:
        return _judge_pass_chunked(
            session, slot, rubric=rubric, chunk_size=chunk_size, model=model, effort=effort,
            stage2_model=stage2_model, stage2_effort=stage2_effort,
            include_side=include_side, include_micro=include_micro, include_regime=include_regime,
            include_market=include_market, include_market_tape=include_market_tape,
            include_peer=include_peer, include_edgar=include_edgar, include_options=include_options,
            include_meridian=include_meridian, shuffle=shuffle, compact=compact, single_report=single_report,
            max_report_chars=max_report_chars, max_market_chars=max_market_chars,
            auto_repair=auto_repair, timeout=timeout, runner=runner,
        )
    t0 = time.monotonic()
    j = _repo_journal()
    screen = json.loads((j / "screens" / "live" / f"{session}-{slot}.json").read_text())
    dossier, dmeta = build_dossier(
        session, slot,
        include_side=include_side, include_micro=include_micro, include_regime=include_regime,
        include_market=include_market, include_market_tape=include_market_tape,
        include_peer=include_peer, include_edgar=include_edgar, include_options=include_options,
        include_meridian=include_meridian, shuffle=shuffle,
        max_report_chars=max_report_chars, max_market_chars=max_market_chars,
        single_report=single_report,
    )
    schema_doc = _COMPACT_SCHEMA_INSTRUCTIONS if compact else _SCHEMA_INSTRUCTIONS
    base_prompt = f"{dossier}\n\n---\n\n## Judging Instructions\n\n{rubric}\n\n{schema_doc}"
    call = runner or _claude_runner

    last_err = None
    total_cost = 0.0
    cache_read = 0
    cache_create = 0
    prompt = base_prompt
    for attempt in (1, 2):
        try:
            resp = call(prompt, model=model, effort=effort, timeout=timeout)
            if resp.get("cost_usd"):
                total_cost += float(resp["cost_usd"])
            if resp.get("cache_read_tokens"):
                cache_read += int(resp["cache_read_tokens"])
            if resp.get("cache_create_tokens"):
                cache_create += int(resp["cache_create_tokens"])
            raw = _extract_json(resp.get("text") or "")
            validated = _validate_draft(raw, session, slot, screen, compact=compact, auto_repair=auto_repair)
            return {
                "ok": True,
                "session": session,
                "pass": slot,
                "model": model,
                "effort": effort,
                "compact": compact,
                "single_report": single_report,
                "attempts": attempt,
                "minutes": round((time.monotonic() - t0) / 60, 2),
                "seconds": round(time.monotonic() - t0, 1),
                "cost_usd": round(total_cost, 4) if total_cost else None,
                "cache_read_tokens": cache_read or None,
                "cache_create_tokens": cache_create or None,
                "dossier": dmeta,
                "summary": str(raw.get("summary") or ""),
                "proposals": validated,
                "at": datetime.now(NY).isoformat(timespec="seconds"),
            }
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            if attempt == 1:
                prompt = (
                    f"{base_prompt}\n\n"
                    f"IMPORTANT: Your previous attempt failed validation with this exact error:\n"
                    f"{last_err}\n\n"
                    f"Return a corrected complete JSON object fixing this error."
                )
    return {
        "ok": False,
        "session": session,
        "pass": slot,
        "model": model,
        "effort": effort,
        "compact": compact,
        "single_report": single_report,
        "attempts": 2,
        "minutes": round((time.monotonic() - t0) / 60, 2),
        "seconds": round(time.monotonic() - t0, 1),
        "cost_usd": round(total_cost, 4) if total_cost else None,
        "cache_read_tokens": cache_read or None,
        "cache_create_tokens": cache_create or None,
        "dossier": dmeta,
        "error": last_err,
        "proposals": [],
        "at": datetime.now(NY).isoformat(timespec="seconds"),
    }


def _select_canary(settled: list[dict], target: int = 8) -> list[dict]:
    """Deterministically pick a stratified canary subset spanning early/late sessions and pass slots."""
    if len(settled) <= target:
        return settled
    # Stratify evenly across chronological order while preferring passes with live takes & varied slots.
    step = len(settled) / target
    picked = []
    used = set()
    for i in range(target):
        lo = int(math.floor(i * step))
        hi = max(lo + 1, int(math.floor((i + 1) * step)))
        bucket = [p for p in settled[lo:hi] if p["key"] not in used]
        if not bucket:
            bucket = [p for p in settled if p["key"] not in used]
        # Prefer passes with moderate candidate count (fast) and >=1 live take for signal density.
        best = max(bucket, key=lambda p: (1 if p.get("live_takes", 0) > 0 else 0, p.get("settled", 0), -p.get("candidates", 0)))
        picked.append(best)
        used.add(best["key"])
    return sorted(picked, key=lambda r: _pass_key(r["session"], r["pass"]))


def select_passes(spec: str = "settled", limit: int | None = None, *, since: str | None = None,
                  until: str | None = None, model: str | None = None) -> list[dict]:
    """Filter replayable passes by `spec`:
      - 'settled': passes with marks and >= 80% settled verdicts
      - 'canary': stratified 8-pass representative subset of settled passes for rapid screening
      - 'all': all passes with marks
      - 'pre-v5' / 'v5' / 'v6': passes in that version with marks
      - comma-separated keys ('2026-11-18-night,2026-11-23-morning') or session dates ('2026-11-18')

    When `model` has a known knowledge cutoff in `MODEL_CUTOFFS` (or `since` is given), passes on or before
    that cutoff are automatically excluded so a newer model can never judge passes inside its training window.
    When `until` is given, passes strictly after `until` are excluded (protects a locked holdout vault).
    """
    avail = [p for p in list_passes() if p["has_marks"] and p["candidates"] > 0]
    cutoff = MODEL_CUTOFFS.get(model or "")
    floor = max(x for x in (cutoff, since) if x) if (cutoff or since) else None
    if floor:
        avail = [p for p in avail if p["session"] > floor]
    if until:
        avail = [p for p in avail if p["session"] <= until]
    if spec == "settled":
        chosen = [p for p in avail if p["settled_frac"] >= 0.8]
    elif spec == "canary":
        chosen = _select_canary([p for p in avail if p["settled_frac"] >= 0.8], target=limit or 8)
        limit = None
    elif spec == "all":
        chosen = avail
    elif spec in ("pre-v5", "v5", "v6"):
        chosen = [p for p in avail if p["version"] == spec]
    else:
        wanted = {tok.strip() for tok in spec.split(",") if tok.strip()}
        chosen = [p for p in avail if p["key"] in wanted or p["session"] in wanted]
    if limit is not None and limit > 0:
        chosen = chosen[:limit]
    return chosen


def run_experiment(name: str, *, variant: str = "v6", prompt_file: Path | None = None,
                   model: str = DEFAULT_MODEL, effort: str | None = None,
                   stage2_model: str | None = None, stage2_effort: str | None = None,
                   passes_spec: str = "settled", workers: int | None = None,
                   include_side: bool | None = None, include_micro: bool = False, include_regime: bool = False,
                   include_market: bool = True, include_market_tape: bool = False,
                   include_peer: bool = False, include_edgar: bool = False, include_options: bool = False,
                   include_meridian: bool = False, shuffle: bool = False, chunk_size: int | None = None,
                   fast: bool = False, compact: bool = False, single_report: bool = False,
                   max_report_chars: int | None = None, hypothesis: str = "",
                   since: str | None = None, until: str | None = None, limit: int | None = None, force: bool = False,
                   root: Path | None = None, runner=None, on_done=None) -> dict:
    """Run (or resume) an offline replay experiment across selected passes in parallel.

    With `fast=True`: enables compact 1-line pass output (full take reasoning kept), single richest report
    per candidate (2,400 char cap), effort='medium' (unless overridden), and full-wave concurrency (19 workers).
    """
    if not re.match(r"^[A-Za-z0-9._-]+$", name):
        raise ValueError("experiment name must contain only letters, digits, '.', '_' or '-'")
    t_wall = time.monotonic()
    use_compact = bool(compact or fast)
    use_single = bool(single_report or fast)
    use_effort = effort or ("medium" if fast else DEFAULT_EFFORT)
    use_workers = workers if workers is not None else (FAST_WORKERS if fast else DEFAULT_WORKERS)
    use_rep_chars = max_report_chars if max_report_chars is not None else (FAST_REPORT_CHARS if use_single else MAX_REPORT_CHARS)
    use_mkt_chars = FAST_MARKET_CHARS if use_single else MAX_MARKET_CHARS

    rubric, use_side, vlabel = resolve_variant(variant, prompt_file, include_side)
    selected = select_passes(passes_spec, limit=limit, since=since, until=until, model=model)
    if not selected:
        cutoff = MODEL_CUTOFFS.get(model)
        extra = f" after cutoff {max(x for x in (cutoff, since) if x)}" if (cutoff or since) else ""
        raise ValueError(f"no replayable passes matched {passes_spec!r}{extra}")

    exp_dir = _replay_root(root) / name
    pass_dir = exp_dir / "passes"
    pass_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "name": name,
        "variant": vlabel,
        "hypothesis": hypothesis.strip() if hypothesis else "",
        "model": model,
        "effort": use_effort,
        "stage2_model": stage2_model,
        "stage2_effort": stage2_effort,
        "include_side": use_side,
        "include_micro": include_micro,
        "include_regime": include_regime,
        "include_market": include_market,
        "include_market_tape": include_market_tape,
        "include_peer": include_peer,
        "include_edgar": include_edgar,
        "include_options": include_options,
        "include_meridian": include_meridian,
        "shuffle": shuffle,
        "chunk_size": chunk_size,
        "fast": fast,
        "compact": use_compact,
        "single_report": use_single,
        "max_report_chars": use_rep_chars,
        "passes_spec": passes_spec,
        "prompt_sha": hashlib.sha256(rubric.encode()).hexdigest()[:12],
        "rubric": rubric,
        "created_at": datetime.now(NY).isoformat(timespec="seconds"),
    }
    storage.atomic_write_text(exp_dir / "meta.json", json.dumps(meta, indent=1) + "\n")

    todo = []
    cached = []
    for p in selected:
        out_p = pass_dir / f"{p['key']}.json"
        if not force and out_p.exists():
            try:
                old = json.loads(out_p.read_text())
                if old.get("ok"):
                    cached.append(old)
                    continue
            except (OSError, ValueError):
                pass
        todo.append(p)

    # LPT (Longest Processing Time first): kick off largest passes first so stragglers never dangle at the end.
    todo.sort(key=lambda p: (-int(p.get("candidates", 0)), _pass_key(p["session"], p["pass"])))

    results = list(cached)
    if todo:
        def _one(p_info: dict) -> dict:
            res = judge_pass(
                p_info["session"], p_info["pass"],
                rubric=rubric, model=model, effort=use_effort,
                stage2_model=stage2_model, stage2_effort=stage2_effort,
                include_side=use_side, include_micro=include_micro, include_regime=include_regime,
                include_market=include_market, include_market_tape=include_market_tape,
                include_peer=include_peer, include_edgar=include_edgar, include_options=include_options,
                include_meridian=include_meridian, shuffle=shuffle,
                compact=use_compact, single_report=use_single,
                max_report_chars=use_rep_chars, max_market_chars=use_mkt_chars,
                chunk_size=chunk_size,
                runner=runner,
            )
            storage.atomic_write_text(pass_dir / f"{p_info['key']}.json",
                                      json.dumps(res, indent=1, default=journal._json_default) + "\n")
            return res

        # When chunk_size is active, each pass fans out internal chunk calls, so cap outer pass concurrency.
        eff_workers = min(use_workers, 5) if (chunk_size and chunk_size > 0) else use_workers
        max_w = max(1, min(eff_workers, len(todo)))
        if max_w == 1:
            for p_info in todo:
                res = _one(p_info)
                results.append(res)
                if on_done:
                    on_done(res)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                futs = {pool.submit(_one, p_info): p_info for p_info in todo}
                for fut in concurrent.futures.as_completed(futs):
                    res = fut.result()
                    results.append(res)
                    if on_done:
                        on_done(res)

    results.sort(key=lambda r: _pass_key(r["session"], r["pass"]))
    return {
        "name": name,
        "dir": str(exp_dir),
        "variant": vlabel,
        "model": model,
        "effort": use_effort,
        "compact": use_compact,
        "single_report": use_single,
        "wall_seconds": round(time.monotonic() - t_wall, 1),
        "total": len(results),
        "cached": len(cached),
        "ok": sum(bool(r.get("ok")) for r in results),
        "failed": [f"{r['session']}-{r['pass']}: {r.get('error')}" for r in results if not r.get("ok")],
        "cost_usd": round(sum(float(r.get("cost_usd") or 0) for r in results), 4),
        "results": results,
    }


def run_sweep(specs: list[tuple[str, str]], *, model: str = DEFAULT_MODEL, effort: str | None = None,
              passes_spec: str = "settled", workers: int | None = None,
              include_side: bool | None = None, include_micro: bool = False, include_regime: bool = False,
              include_market: bool = True, include_market_tape: bool = False,
              include_peer: bool = False, include_edgar: bool = False, include_meridian: bool = False,
              shuffle: bool = False,
              fast: bool = True, compact: bool = True, single_report: bool = True,
              max_report_chars: int | None = None, since: str | None = None, until: str | None = None,
              limit: int | None = None, force: bool = False,
              root: Path | None = None, runner=None, on_done=None) -> list[dict]:
    """Run multiple (experiment_name, variant_or_prompt_path) arms in pass-major order for prompt-cache reuse.

    For each pass, arm #1 warms Anthropic's KV cache on the frozen dossier prefix, and arms #2..K immediately
    fire in parallel while the 5-minute prompt cache is hot. Multiple passes also run concurrently up to `workers`.
    """
    if not specs:
        raise ValueError("sweep requires at least one name:variant arm")
    t_wall = time.monotonic()
    use_compact = bool(compact or fast)
    use_single = bool(single_report or fast)
    use_effort = effort or ("medium" if fast else DEFAULT_EFFORT)
    use_workers = workers if workers is not None else (FAST_WORKERS if fast else DEFAULT_WORKERS)
    use_rep_chars = max_report_chars if max_report_chars is not None else (FAST_REPORT_CHARS if use_single else MAX_REPORT_CHARS)
    use_mkt_chars = FAST_MARKET_CHARS if use_single else MAX_MARKET_CHARS

    selected = select_passes(passes_spec, limit=limit, since=since, until=until, model=model)
    if not selected:
        raise ValueError(f"no replayable passes matched {passes_spec!r}")
    selected.sort(key=lambda p: (-int(p.get("candidates", 0)), _pass_key(p["session"], p["pass"])))

    arms = []
    for name, target in specs:
        if not re.match(r"^[A-Za-z0-9._-]+$", name):
            raise ValueError(f"invalid experiment name {name!r}")
        pf = Path(target) if Path(target).exists() and target not in VARIANTS else None
        rubric, use_side, vlabel = resolve_variant(target if pf is None else "v6", pf, include_side)
        exp_dir = _replay_root(root) / name
        pass_dir = exp_dir / "passes"
        pass_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "name": name, "variant": vlabel, "model": model, "effort": use_effort,
            "include_side": use_side, "include_micro": include_micro, "include_regime": include_regime,
            "include_market": include_market, "include_market_tape": include_market_tape,
            "include_peer": include_peer, "include_edgar": include_edgar, "include_meridian": include_meridian,
            "shuffle": shuffle, "fast": fast,
            "compact": use_compact, "single_report": use_single, "max_report_chars": use_rep_chars,
            "passes_spec": passes_spec, "prompt_sha": hashlib.sha256(rubric.encode()).hexdigest()[:12],
            "rubric": rubric, "created_at": datetime.now(NY).isoformat(timespec="seconds"),
        }
        storage.atomic_write_text(exp_dir / "meta.json", json.dumps(meta, indent=1) + "\n")
        arms.append({
            "name": name, "variant": vlabel, "rubric": rubric, "include_side": use_side,
            "exp_dir": exp_dir, "pass_dir": pass_dir, "results": [], "cached": 0,
        })

    def _run_arm_pass(arm: dict, p_info: dict) -> tuple[str, dict]:
        out_p = arm["pass_dir"] / f"{p_info['key']}.json"
        if not force and out_p.exists():
            try:
                old = json.loads(out_p.read_text())
                if old.get("ok"):
                    arm["cached"] += 1
                    return arm["name"], old
            except (OSError, ValueError):
                pass
        res = judge_pass(
            p_info["session"], p_info["pass"],
            rubric=arm["rubric"], model=model, effort=use_effort,
            include_side=arm["include_side"], include_micro=include_micro, include_regime=include_regime,
            include_market=include_market, include_market_tape=include_market_tape,
            include_peer=include_peer, include_edgar=include_edgar, include_meridian=include_meridian, shuffle=shuffle,
            compact=use_compact, single_report=use_single,
            max_report_chars=use_rep_chars, max_market_chars=use_mkt_chars,
            runner=runner,
        )
        storage.atomic_write_text(out_p, json.dumps(res, indent=1, default=journal._json_default) + "\n")
        if on_done:
            on_done(arm["name"], res)
        return arm["name"], res

    # Stage 1: warm the prompt cache across all selected passes with arm[0] in parallel.
    # Stage 2: as soon as arm[0] completes a pass, immediately fan out arms[1:] for that pass on the warm KV cache!
    arm_map = {a["name"]: a for a in arms}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, use_workers)) as pool:
        first_futs = {pool.submit(_run_arm_pass, arms[0], p): p for p in selected}
        rest_futs: list[concurrent.futures.Future] = []
        for fut in concurrent.futures.as_completed(first_futs):
            p_info = first_futs[fut]
            nm, res = fut.result()
            arm_map[nm]["results"].append(res)
            for arm in arms[1:]:
                rest_futs.append(pool.submit(_run_arm_pass, arm, p_info))
        for fut in concurrent.futures.as_completed(rest_futs):
            nm, res = fut.result()
            arm_map[nm]["results"].append(res)

    wall_s = round(time.monotonic() - t_wall, 1)
    summaries = []
    for arm in arms:
        arm["results"].sort(key=lambda r: _pass_key(r["session"], r["pass"]))
        summaries.append({
            "name": arm["name"],
            "dir": str(arm["exp_dir"]),
            "variant": arm["variant"],
            "model": model,
            "effort": use_effort,
            "wall_seconds": wall_s,
            "total": len(arm["results"]),
            "cached": arm["cached"],
            "ok": sum(bool(r.get("ok")) for r in arm["results"]),
            "failed": [f"{r['session']}-{r['pass']}: {r.get('error')}" for r in arm["results"] if not r.get("ok")],
            "cost_usd": round(sum(float(r.get("cost_usd") or 0) for r in arm["results"]), 4),
            "results": arm["results"],
        })
    return summaries


# ---- Scoring & Paired A/B Comparison ------------------------------------------------------------------------

def _load_experiment_proposals(name: str, root: Path | None = None) -> tuple[dict, list[dict]]:
    exp_dir = _replay_root(root) / name
    if not exp_dir.exists():
        raise FileNotFoundError(f"replay experiment not found: {exp_dir}")
    meta = json.loads((exp_dir / "meta.json").read_text()) if (exp_dir / "meta.json").exists() else {"name": name}
    props = []
    for p in sorted((exp_dir / "passes").glob("*.json")):
        doc = json.loads(p.read_text())
        if doc.get("ok"):
            props.extend(doc.get("proposals") or [])
    return meta, props


def _price_fallback(sym: str, at_iso: str | None, session: str, close_map: dict, raw_map: dict, ix: dict) -> float | None:
    """Fallback pass-time price if a replay judge swapped to a hedge ETF absent from entries/<session>.json marks."""
    d = date.fromisoformat(session)
    if at_iso and sym in ix and not ix[sym].empty:
        at = datetime.fromisoformat(at_iso).astimezone(NY)
        s = ix[sym]
        before = s[s.index <= at]
        if not before.empty and (at - before.index[-1]).total_seconds() <= 6 * 3600:
            return float(before.iloc[-1])
    prev = journal.previous_trading_day(d)
    rs = raw_map.get(sym)
    if rs is not None and not rs.empty:
        le = rs[rs.index <= prev]
        if not le.empty:
            return float(le.iloc[-1])
    cs = close_map.get(sym)
    if cs is not None and not cs.empty:
        le = cs[cs.index <= prev]
        if not le.empty:
            return float(le.iloc[-1])
    return None


def _outcome_cache_key(today_iso: str, sess: str, slot: str, marks_at: str,
                       long_syms: list[str], short_syms: list[str], plan: dict) -> str:
    stop = ((plan or {}).get("stop") or {}).get("spread_pct")
    hor = (plan or {}).get("horizon_days")
    return f"{today_iso}|{sess}|{slot}|{marks_at}|{','.join(long_syms)}|{','.join(short_syms)}|{hor}|{stop}"


def _load_outcome_cache(cache_path: Path) -> dict[str, dict | None]:
    if not cache_path.exists():
        return {}
    try:
        obj = json.loads(cache_path.read_text())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def score_proposals(props: list[dict], *, today: date | None = None,
                    cache_root: Path | None = None, use_cache: bool = True) -> list[dict]:
    """Score any list of proposals (replayed or live) using learn._mark_outcome's exact 5-minute-bar stop replay.

    Persists exact 5m-bar replay outcomes in `_outcome_cache.json` keyed by `(today, session, pass, marks_at,
    long, short, horizon, stop)` so repeated `fr replay score` calls skip parquet reloads (~100x faster).
    """
    if not props:
        return []
    today_eff = today or datetime.now(NY).date()
    today_iso = today_eff.isoformat()
    cache_path = _replay_root(cache_root) / OUTCOME_CACHE_FILE
    cache = _load_outcome_cache(cache_path) if use_cache else {}
    cache_dirty = False

    # Pre-check marks and identify only the symbols whose outcomes actually miss the cache.
    marks_by_pass: dict[tuple[str, str], dict | None] = {}
    need_symbols: set[str] = set()
    plan_keys: list[tuple[str | None, str | None, tuple[list[str], list[str]] | None, dict | None]] = []
    for p in props:
        sess = p["session"]
        slot = p.get("pass") or ""
        pk = (sess, slot)
        if pk not in marks_by_pass:
            marks_by_pass[pk] = entries.marks(sess, slot)
        m = marks_by_pass[pk]
        if not (p.get("plan") and (p["long"] or p["short"]) and m and m.get("prices")):
            plan_keys.append((None, None, None, None))
            continue
        marks_at = str(m.get("at") or "")
        own_legs = (list(p["long"]), list(p["short"]))
        def_legs, def_plan = learn._default_legs_and_plan(p)
        k_own = _outcome_cache_key(today_iso, sess, slot, marks_at, own_legs[0], own_legs[1], p["plan"])
        k_def = k_own if (def_legs == own_legs and def_plan == p["plan"]) else _outcome_cache_key(
            today_iso, sess, slot, marks_at, def_legs[0], def_legs[1], def_plan
        )
        plan_keys.append((k_own, k_def, def_legs, def_plan))
        if (not use_cache) or (k_own not in cache) or (k_def not in cache):
            need_symbols.update(own_legs[0])
            need_symbols.update(own_legs[1])
            need_symbols.update(def_legs[0])
            need_symbols.update(def_legs[1])
            if h := (p.get("signal") or {}).get("hedge"):
                need_symbols.add(h)

    px = pd.DataFrame()
    indexed = ({}, {})
    close_map: dict = {}
    raw_map: dict = {}
    ix: dict = {}
    if need_symbols:
        syms = sorted(need_symbols | {"SPY"})
        px = bars.load(syms)
        indexed = learn._index_bars(px)
        close_map, raw_map = indexed
        ix = bars.load_intraday(syms)

    again = learn.repeats(props)
    spread_cache: dict[str, dict | None] = {}
    out = []
    for p, (k_own, k_def, def_legs, def_plan) in zip(props, plan_keys):
        sess = p["session"]
        slot = p.get("pass") or ""
        plan = def_plan_res = None
        if k_own is not None:
            if use_cache and k_own in cache and k_def in cache:
                plan = cache[k_own]
                def_plan_res = cache[k_def]
            else:
                m = marks_by_pass[(sess, slot)]
                prices = dict(m["prices"])
                for sym in [*p["long"], *p["short"], *((p.get("signal") or {}).get("hedge") and [(p.get("signal") or {}).get("hedge")] or [])]:
                    if sym not in prices:
                        fb = _price_fallback(sym, m.get("at"), sess, close_map, raw_map, ix)
                        if fb is not None:
                            prices[sym] = round(fb, 4)
                marks_use = {**m, "prices": prices}
                if not px.empty:
                    if use_cache and k_own in cache:
                        plan = cache[k_own]
                    else:
                        plan = learn._mark_outcome(p, px, ix, today=today_eff, marks=marks_use, _indexed=indexed)
                        if use_cache:
                            cache[k_own] = plan
                            cache_dirty = True
                    if k_def == k_own:
                        def_plan_res = plan
                    elif use_cache and k_def in cache:
                        def_plan_res = cache[k_def]
                    else:
                        def_plan_res = learn._mark_outcome(p, px, ix, today=today_eff, override_legs=def_legs,
                                                           override_plan=def_plan, marks=marks_use, _indexed=indexed)
                        if use_cache:
                            cache[k_def] = def_plan_res
                            cache_dirty = True

        done = bool(plan) and plan["status"] in ("time", "stopped")
        def_done = bool(def_plan_res) and def_plan_res["status"] in ("time", "stopped")
        if sess not in spread_cache:
            spread_cache[sess] = spreads.load(sess)
        tr = spreads.verdict(p, spread_cache[sess], None, None)
        stop_pct = ((p.get("plan") or {}).get("stop") or {}).get("spread_pct")
        plan_bps = plan["bps"] if done else None
        plan_so_far = plan["bps"] if plan and not done and "bps" in plan else None
        def_bps = def_plan_res["bps"] if def_done else None
        def_so_far = def_plan_res["bps"] if def_plan_res and not def_done and "bps" in def_plan_res else None
        out.append({
            "id": p["id"],
            "session": sess,
            "pass": slot,
            "pass_key": f"{sess}-{slot}",
            "name": p["name"],
            "kind": p["kind"],
            "setup": p["setup"],
            "door": p.get("door"),
            "route": p.get("route"),
            "direction": p["direction"],
            "decision": p["decision"],
            "verdict": p["decision"],
            "conviction": p["conviction"],
            "p_win": p.get("p_win"),
            "rank": p.get("rank"),
            "ranked": p.get("ranked"),
            "stop_pct": stop_pct,
            "horizon_days": (p.get("plan") or {}).get("horizon_days"),
            "repeat_of": again.get(p["id"]),
            "tradeable": tr["tradeable"],
            "plan_status": plan["status"] if plan else None,
            "plan_bps": plan_bps,
            "plan_mature": bool(plan and plan.get("mature")),
            "plan_so_far_bps": plan_so_far,
            "plan_r": rules.r_multiple(plan_bps, stop_pct),
            "eff_bps": plan_bps if plan_bps is not None else plan_so_far,
            "eff_r": rules.r_multiple(plan_bps if plan_bps is not None else plan_so_far, stop_pct),
            "default_plan_bps": def_bps,
            "default_plan_mature": bool(def_plan_res and def_plan_res.get("mature")),
            "default_eff_bps": def_bps if def_bps is not None else def_so_far,
            "spy_bps": plan.get("spy_bps") if done else None,
        })
    if use_cache and cache_dirty:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        storage.atomic_write_text(cache_path, json.dumps(cache, separators=(",", ":"), default=journal._json_default))
    return out


def _summarize_arm(rows: list[dict], *, settled_only: bool = True, cost_bps: float = learn.EST_COST_BPS) -> dict:
    """Compute core metrics for one arm (replay variant or live baseline)."""
    if settled_only:
        usable = [r for r in rows if r["plan_bps"] is not None and r.get("plan_mature")]
        bp_key, def_key, r_key = "plan_bps", "default_plan_bps", "plan_r"
    else:
        usable = [r for r in rows if r["eff_bps"] is not None]
        bp_key, def_key, r_key = "eff_bps", "default_eff_bps", "eff_r"

    takes = [r for r in usable if r["decision"] == "take"]
    passes_ = [r for r in usable if r["decision"] == "pass"]
    t_bp = [float(r[bp_key]) for r in takes]
    p_bp = [float(r[bp_key]) for r in passes_]
    t_def = [float(r[def_key]) for r in takes if r.get(def_key) is not None]
    p_def = [float(r[def_key]) for r in passes_ if r.get(def_key) is not None]
    t_r = [float(r[r_key]) for r in takes if r.get(r_key) is not None]

    # Session-clustered take-minus-pass gap (default plan after costs)
    by_sess: dict[str, list[dict]] = {}
    for r in usable:
        by_sess.setdefault(r["session"], []).append(r)
    sess_gaps = []
    for _, g in sorted(by_sess.items()):
        ts = [float(r[def_key]) for r in g if r["decision"] == "take" and r.get(def_key) is not None]
        ps = [float(r[def_key]) for r in g if r["decision"] == "pass" and r.get(def_key) is not None]
        if ts and ps:
            sess_gaps.append(mean(ts) - mean(ps) - cost_bps)

    # Pass-level rank IC
    pass_ics: dict[str, float] = {}
    pass_only_ics: dict[str, float] = {}
    by_pass: dict[str, list[dict]] = {}
    for r in usable:
        by_pass.setdefault(r["pass_key"], []).append(r)
    for pk, g in sorted(by_pass.items()):
        ranked = [r for r in g if r.get("rank")]
        if len(ranked) >= learn.MIN_RANKED:
            ic = learn._spearman([-r["rank"] for r in ranked], [float(r[bp_key]) for r in ranked])
            if ic is not None:
                pass_ics[pk] = ic
        rp = [r for r in ranked if r["decision"] == "pass"]
        if len(rp) >= learn.MIN_RANKED:
            icp = learn._spearman([-r["rank"] for r in rp], [float(r[bp_key]) for r in rp])
            if icp is not None:
                pass_only_ics[pk] = icp

    ic_vals = list(pass_ics.values())
    ic_sd = learn._sample_sd(ic_vals) if len(ic_vals) >= 3 else None
    ic_t = round(mean(ic_vals) / (ic_sd / math.sqrt(len(ic_vals))), 2) if ic_sd and ic_sd > 0 else None

    conv_counts = {str(c): sum(r["conviction"] == c for r in rows) for c in range(1, 6)}
    pw_t = [r["p_win"] for r in rows if r["decision"] == "take" and r.get("p_win") is not None]
    pw_p = [r["p_win"] for r in rows if r["decision"] == "pass" and r.get("p_win") is not None]

    return {
        "n": len(usable),
        "n_all": len(rows),
        "passes": len(by_pass),
        "takes": len(takes),
        "take_rate": round(len(takes) / len(usable), 3) if usable else 0.0,
        "take_mean_bp": round(mean(t_bp), 1) if t_bp else None,
        "take_med_bp": round(median(t_bp), 1) if t_bp else None,
        "take_win": round(sum(x > 0 for x in t_bp) / len(t_bp), 3) if t_bp else None,
        "take_mean_r": round(mean(t_r), 3) if t_r else None,
        "pass_mean_bp": round(mean(p_bp), 1) if p_bp else None,
        "raw_gap_bp": round(mean(t_bp) - mean(p_bp) - cost_bps, 1) if t_bp and p_bp else None,
        "default_gap_bp": round(mean(t_def) - mean(p_def) - cost_bps, 1) if t_def and p_def else None,
        "session_clustered": learn._session_stat(sess_gaps),
        "rank_ic": round(mean(ic_vals), 3) if ic_vals else None,
        "rank_ic_t": ic_t,
        "rank_ic_pos": f"{sum(x > 0 for x in ic_vals)}/{len(ic_vals)}" if ic_vals else "0/0",
        "pass_only_ic": round(mean(pass_only_ics.values()), 3) if pass_only_ics else None,
        "conviction_counts": conv_counts,
        "p_win_take": {"min": min(pw_t), "med": round(median(pw_t), 1), "max": max(pw_t)} if pw_t else None,
        "p_win_pass": {"min": min(pw_p), "med": round(median(pw_p), 1), "max": max(pw_p)} if pw_p else None,
        "_pass_ics": pass_ics,
    }


def _paired_diff(var_rows: list[dict], base_rows: list[dict], *, settled_only: bool = True) -> dict:
    """Paired A/B comparison on the exact same (pass_key, name) candidates."""
    bp_key = "plan_bps" if settled_only else "eff_bps"
    def_key = "default_plan_bps" if settled_only else "default_eff_bps"
    r_key = "plan_r" if settled_only else "eff_r"

    def filt(rs: list[dict]) -> dict[tuple[str, str], dict]:
        out = {}
        for r in rs:
            ok = (r["plan_bps"] is not None and r.get("plan_mature")) if settled_only else (r["eff_bps"] is not None)
            if ok:
                out[(r["pass_key"], r["name"])] = r
        return out

    vm, bm = filt(var_rows), filt(base_rows)
    common_keys = sorted(set(vm) & set(bm))
    agreed, added, dropped = [], [], []
    for k in common_keys:
        vr, br = vm[k], bm[k]
        vt, bt = vr["decision"] == "take", br["decision"] == "take"
        if vt and bt:
            agreed.append((vr, br))
        elif vt and not bt:
            added.append((vr, br))
        elif bt and not vt:
            dropped.append((vr, br))

    def _bucket(pairs: list[tuple[dict, dict]], use_var: bool = True) -> dict:
        if not pairs:
            return {"n": 0}
        rs = [a if use_var else b for a, b in pairs]
        bps = [float(r[bp_key]) for r in rs]
        defs = [float(r[def_key]) for r in rs if r.get(def_key) is not None]
        rm = [float(r[r_key]) for r in rs if r.get(r_key) is not None]
        return {
            "n": len(rs),
            "mean_bp": round(mean(bps), 1),
            "med_bp": round(median(bps), 1),
            "default_bp": round(mean(defs), 1) if defs else None,
            "mean_r": round(mean(rm), 3) if rm else None,
            "win": round(sum(x > 0 for x in bps) / len(bps), 3),
        }

    # Paired pass-by-pass delta in take-minus-pass and rank IC
    common_passes = sorted({k[0] for k in common_keys})
    ic_deltas, gap_deltas = [], []
    for pk in common_passes:
        vg = [vm[k] for k in common_keys if k[0] == pk]
        bg = [bm[k] for k in common_keys if k[0] == pk]
        if len(vg) >= learn.MIN_RANKED:
            iv = learn._spearman([-r["rank"] for r in vg if r.get("rank")], [float(r[bp_key]) for r in vg if r.get("rank")])
            ib = learn._spearman([-r["rank"] for r in bg if r.get("rank")], [float(r[bp_key]) for r in bg if r.get("rank")])
            if iv is not None and ib is not None:
                ic_deltas.append(iv - ib)
        vt_bp = [float(r[def_key]) for r in vg if r["decision"] == "take" and r.get(def_key) is not None]
        vp_bp = [float(r[def_key]) for r in vg if r["decision"] == "pass" and r.get(def_key) is not None]
        bt_bp = [float(r[def_key]) for r in bg if r["decision"] == "take" and r.get(def_key) is not None]
        bp_bp = [float(r[def_key]) for r in bg if r["decision"] == "pass" and r.get(def_key) is not None]
        if vt_bp and vp_bp and bt_bp and bp_bp:
            gap_deltas.append((mean(vt_bp) - mean(vp_bp)) - (mean(bt_bp) - mean(bp_bp)))

    def _paired_stat(vals: list[float], dec: int = 1) -> dict:
        if not vals:
            return {"n": 0, "mean": None, "t": None}
        sd = learn._sample_sd(vals) if len(vals) >= 3 else None
        t = round(mean(vals) / (sd / math.sqrt(len(vals))), 2) if sd and sd > 0 else None
        return {"n": len(vals), "mean": round(mean(vals), dec), "pos": f"{sum(x > 0 for x in vals)}/{len(vals)}", "t": t}

    union_takes = len(agreed) + len(added) + len(dropped)
    return {
        "common_candidates": len(common_keys),
        "common_passes": len(common_passes),
        "take_jaccard": round(len(agreed) / union_takes, 3) if union_takes else None,
        "agreed_takes": _bucket(agreed, use_var=True),
        "added_takes": _bucket(added, use_var=True),
        "dropped_takes": _bucket(dropped, use_var=False),
        "paired_ic_delta": _paired_stat(ic_deltas, dec=3),
        "paired_gap_delta_bp": _paired_stat(gap_deltas, dec=1),
    }


def score_experiment(name: str, *, compare: str | None = "live", split: str | None = None,
                     all_so_far: bool = False, root: Path | None = None, today: date | None = None) -> dict:
    """Score a saved replay experiment and optionally run a paired A/B comparison against 'live' or another replay."""
    meta, var_props = _load_experiment_proposals(name, root=root)
    if not var_props:
        raise ValueError(f"experiment {name!r} has no successful replayed passes to score")
    var_rows = score_proposals(var_props, today=today, cache_root=root)
    replayed_passes = {r["pass_key"] for r in var_rows}
    settled_only = not all_so_far

    base_rows = None
    base_label = None
    if compare and str(compare).lower() != "none":
        if compare == "live":
            base_label = "live"
            live_props = [p for p in proposals.every() if f"{p['session']}-{p.get('pass') or ''}" in replayed_passes and p.get("kind") != "own"]
            base_rows = score_proposals(live_props, today=today, cache_root=root)
        else:
            base_label = compare
            _, b_props = _load_experiment_proposals(compare, root=root)
            b_props = [p for p in b_props if f"{p['session']}-{p.get('pass') or ''}" in replayed_passes]
            base_rows = score_proposals(b_props, today=today, cache_root=root)

    def _pack(vr: list[dict], br: list[dict] | None) -> dict:
        v_sum = _summarize_arm(vr, settled_only=settled_only)
        v_sum.pop("_pass_ics", None)
        out = {"variant": v_sum}
        if br is not None:
            b_sum = _summarize_arm(br, settled_only=settled_only)
            b_sum.pop("_pass_ics", None)
            out["baseline"] = b_sum
            out["paired"] = _paired_diff(vr, br, settled_only=settled_only)
        return out

    result = {
        "name": name,
        "meta": {k: v for k, v in meta.items() if k != "rubric"},
        "compare": base_label,
        "settled_only": settled_only,
        "passes": sorted(replayed_passes),
        "overall": _pack(var_rows, base_rows),
    }
    if split:
        v_tr = [r for r in var_rows if r["session"] <= split]
        v_ho = [r for r in var_rows if r["session"] > split]
        b_tr = [r for r in base_rows if r["session"] <= split] if base_rows is not None else None
        b_ho = [r for r in base_rows if r["session"] > split] if base_rows is not None else None
        result["split"] = {
            "cutoff": split,
            "train": _pack(v_tr, b_tr),
            "holdout": _pack(v_ho, b_ho),
        }
    return result


def format_report(res: dict) -> str:
    """Human-readable terminal scorecard for `fr replay score`."""
    m = res["meta"]
    mode = "settled only" if res["settled_only"] else "all priced so far"
    lines = [
        f"Replay scorecard: {res['name']}  ({m.get('variant')}, {m.get('model')} / {m.get('effort')}, "
        f"{len(res['passes'])} passes, {mode})",
        f"  side_facts={bool(m.get('include_side'))}  shuffle={bool(m.get('shuffle'))}  prompt_sha={m.get('prompt_sha')}",
    ]

    def _fmt_arm(label: str, a: dict) -> list[str]:
        sc = a["session_clustered"]
        conv = " ".join(f"c{k}:{v}" for k, v in a["conviction_counts"].items() if v)
        pw = ""
        if a.get("p_win_take"):
            pt = a["p_win_take"]
            pw = f"  p_win(take) {pt['min']}-{pt['max']} (med {pt['med']})"
        return [
            f"  [{label}] n={a['n']} ({a['passes']} passes), takes={a['takes']} ({a['take_rate']*100:.1f}%)",
            f"    takes:   mean {a['take_mean_bp']:+.1f} bp  med {a['take_med_bp']:+.1f}  win {a['take_win']*100:.0f}%  mean_r {a['take_mean_r']:+.2f}R"
            if a["take_mean_bp"] is not None else "    takes:   none",
            f"    passes:  mean {a['pass_mean_bp']:+.1f} bp | gap (default-plan, net 25bp): {a['default_gap_bp']:+.1f} bp  "
            f"(sess t={sc['t']}, p={sc['p_value']})"
            if a["default_gap_bp"] is not None else f"    passes:  mean {a['pass_mean_bp']} bp",
            f"    rank IC: {a['rank_ic']:+.3f} (t={a['rank_ic_t']}, pos {a['rank_ic_pos']}) | pass-only IC: {a['pass_only_ic']}"
            if a["rank_ic"] is not None else "    rank IC: n/a",
            f"    conv:    {conv}{pw}",
        ]

    def _fmt_block(title: str, blk: dict) -> None:
        lines.append(f"\n{title}")
        lines.extend(_fmt_arm(res["name"], blk["variant"]))
        if "baseline" in blk:
            lines.extend(_fmt_arm(res["compare"], blk["baseline"]))
            pd_ = blk["paired"]
            ic_d = pd_["paired_ic_delta"]
            gp_d = pd_["paired_gap_delta_bp"]
            lines.append(f"  [Paired A/B vs {res['compare']}] common={pd_['common_candidates']} across {pd_['common_passes']} passes, take overlap (Jaccard)={pd_['take_jaccard']}")
            if gp_d["n"]:
                lines.append(f"    paired gap delta (var - base): {gp_d['mean']:+.1f} bp (pos {gp_d['pos']}, t={gp_d['t']})")
            if ic_d["n"]:
                lines.append(f"    paired IC delta  (var - base): {ic_d['mean']:+.3f} (pos {ic_d['pos']}, t={ic_d['t']})")
            for lbl, key in (("Agreed takes", "agreed_takes"), ("Added takes (var only)", "added_takes"), ("Dropped takes (base only)", "dropped_takes")):
                b = pd_[key]
                if b["n"]:
                    lines.append(f"    {lbl:<26s}: n={b['n']:2d}  mean {b['mean_bp']:+6.1f} bp (def {b['default_bp']:+6.1f})  med {b['med_bp']:+6.1f}  win {b['win']*100:4.0f}%  R {b['mean_r']:+.2f}")
                else:
                    lines.append(f"    {lbl:<26s}: n= 0")

    _fmt_block("Overall", res["overall"])
    if "split" in res:
        cut = res["split"]["cutoff"]
        _fmt_block(f"Train (session <= {cut})", res["split"]["train"])
        _fmt_block(f"Holdout (session > {cut})", res["split"]["holdout"])
    return "\n".join(lines)


# ---- Structured Experiment Registry & Leaderboard -----------------------------------------------------------

def conviction_breakdown(rows: list[dict], *, settled_only: bool = True) -> dict[str, dict]:
    """Per-conviction-tier (c1..c5) settled performance summary."""
    bp_key = "plan_bps" if settled_only else "eff_bps"
    r_key = "plan_r" if settled_only else "eff_r"
    out: dict[str, dict] = {}
    for c in range(1, 6):
        g = [
            r for r in rows
            if r["conviction"] == c
            and ((r["plan_bps"] is not None and r.get("plan_mature")) if settled_only else r["eff_bps"] is not None)
        ]
        if not g:
            continue
        bps = [float(r[bp_key]) for r in g]
        rs = [float(r[r_key]) for r in g if r.get(r_key) is not None]
        out[f"c{c}"] = {
            "n": len(g),
            "mean_bp": round(mean(bps), 1),
            "med_bp": round(median(bps), 1),
            "win": round(sum(x > 0 for x in bps) / len(bps), 3),
            "mean_r": round(mean(rs), 3) if rs else None,
        }
    return out


def _experiment_runtime_stats(exp_dir: Path) -> dict:
    docs = []
    for p in sorted((exp_dir / "passes").glob("*.json")) if (exp_dir / "passes").exists() else []:
        try:
            d = json.loads(p.read_text())
            if d.get("ok"):
                docs.append(d)
        except (OSError, ValueError):
            pass
    if not docs:
        return {"passes_ok": 0, "cost_usd": 0.0, "avg_sec": None, "max_sec": None, "retries": 0, "avg_dossier_chars": None}
    secs = [float(d["seconds"]) if d.get("seconds") is not None else float(d.get("minutes") or 0) * 60.0 for d in docs]
    costs = [float(d.get("cost_usd") or 0.0) for d in docs]
    dchars = [int((d.get("dossier") or {}).get("chars") or 0) for d in docs if (d.get("dossier") or {}).get("chars")]
    return {
        "passes_ok": len(docs),
        "cost_usd": round(sum(costs), 2),
        "avg_sec": round(mean(secs), 1) if secs else None,
        "max_sec": round(max(secs), 1) if secs else None,
        "retries": sum(int(d.get("attempts") or 1) > 1 for d in docs),
        "avg_dossier_chars": int(mean(dchars)) if dchars else None,
    }


def build_registry(*, baseline: str = "fast_v6", split: str = "2026-11-20",
                   min_passes: int = 5, root: Path | None = None, today: date | None = None) -> dict:
    """Score all saved experiments and write structured registry.json, registry.csv, LEADERBOARD.md, and per-exp scorecards."""
    r = _replay_root(root)
    r.mkdir(parents=True, exist_ok=True)
    exp_dirs = sorted(
        d for d in r.iterdir()
        if d.is_dir() and not d.name.startswith("_") and d.name != "prompts" and (d / "passes").exists()
    )

    entries_list: list[dict] = []
    ref_passes: set[str] | None = None
    have_baseline = (r / baseline / "passes").exists()

    for d in exp_dirs:
        rt = _experiment_runtime_stats(d)
        if rt["passes_ok"] < min_passes:
            continue
        meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {"name": d.name}
        cmp_base = baseline if (have_baseline and d.name != baseline) else None
        sc_live = score_experiment(d.name, compare="live", split=split, root=root, today=today)
        sc_base = score_experiment(d.name, compare=cmp_base, split=split, root=root, today=today) if cmp_base else None
        _, props = _load_experiment_proposals(d.name, root=root)
        rows = score_proposals(props, today=today, cache_root=root)
        conv = conviction_breakdown(rows, settled_only=True)

        if ref_passes is None or len(sc_live["passes"]) > len(ref_passes):
            ref_passes = set(sc_live["passes"])

        scorecard_doc = {
            "name": d.name,
            "generated_at": datetime.now(NY).isoformat(timespec="seconds"),
            "config": {k: v for k, v in meta.items() if k != "rubric"},
            "runtime": rt,
            "conviction_breakdown": conv,
            "vs_live": sc_live,
            "vs_baseline": sc_base,
        }
        storage.atomic_write_text(d / "scorecard.json", json.dumps(scorecard_doc, indent=1, default=journal._json_default) + "\n")

        ov = sc_live["overall"]["variant"]
        tr = sc_live["split"]["train"]["variant"] if "split" in sc_live else {}
        ho = sc_live["split"]["holdout"]["variant"] if "split" in sc_live else {}
        p_live = sc_live["overall"].get("paired") or {}
        p_base = (sc_base["overall"].get("paired") or {}) if sc_base else {}
        entries_list.append({
            "name": d.name,
            "variant": meta.get("variant"),
            "hypothesis": meta.get("hypothesis") or "",
            "model": meta.get("model"),
            "effort": meta.get("effort"),
            "stage2_model": meta.get("stage2_model"),
            "stage2_effort": meta.get("stage2_effort"),
            "fast": bool(meta.get("fast")),
            "compact": bool(meta.get("compact")),
            "single_report": bool(meta.get("single_report")),
            "include_side": bool(meta.get("include_side")),
            "include_micro": bool(meta.get("include_micro")),
            "include_regime": bool(meta.get("include_regime")),
            "include_market": bool(meta.get("include_market", True)),
            "include_market_tape": bool(meta.get("include_market_tape")),
            "include_peer": bool(meta.get("include_peer")),
            "include_edgar": bool(meta.get("include_edgar")),
            "include_options": bool(meta.get("include_options")),
            "include_meridian": bool(meta.get("include_meridian")),
            "shuffle": bool(meta.get("shuffle")),
            "chunk_size": meta.get("chunk_size"),
            "prompt_sha": meta.get("prompt_sha"),
            "created_at": meta.get("created_at"),
            "runtime": rt,
            "overall": ov,
            "train": tr,
            "holdout": ho,
            "conviction_breakdown": conv,
            "paired_vs_live": p_live,
            "paired_vs_baseline": p_base,
            "baseline_name": cmp_base,
        })

    # Include live reference arm scored on the exact same reference passes
    live_ref = None
    if ref_passes:
        live_props = [p for p in proposals.every() if f"{p['session']}-{p.get('pass') or ''}" in ref_passes and p.get("kind") != "own"]
        live_rows = score_proposals(live_props, today=today, cache_root=root)
        lv_ov = _summarize_arm(live_rows, settled_only=True)
        lv_ov.pop("_pass_ics", None)
        lv_tr = _summarize_arm([x for x in live_rows if x["session"] <= split], settled_only=True)
        lv_tr.pop("_pass_ics", None)
        lv_ho = _summarize_arm([x for x in live_rows if x["session"] > split], settled_only=True)
        lv_ho.pop("_pass_ics", None)
        live_ref = {
            "name": "live",
            "passes": len(ref_passes),
            "overall": lv_ov,
            "train": lv_tr,
            "holdout": lv_ho,
            "conviction_breakdown": conviction_breakdown(live_rows, settled_only=True),
        }

    # Sort leaderboard by (default_gap_bp, rank_ic) descending
    entries_list.sort(
        key=lambda e: (
            e["overall"].get("default_gap_bp") if e["overall"].get("default_gap_bp") is not None else -9999.0,
            e["overall"].get("rank_ic") if e["overall"].get("rank_ic") is not None else -9.0,
        ),
        reverse=True,
    )

    registry = {
        "generated_at": datetime.now(NY).isoformat(timespec="seconds"),
        "baseline": baseline if have_baseline else None,
        "split_cutoff": split,
        "min_passes": min_passes,
        "live": live_ref,
        "experiments": entries_list,
    }
    storage.atomic_write_text(r / "registry.json", json.dumps(registry, indent=1, default=journal._json_default) + "\n")

    # Flat CSV for spreadsheet / pandas analysis
    csv_cols = [
        "name", "variant", "model", "effort", "fast", "include_side", "passes", "n", "takes", "take_rate",
        "take_mean_bp", "take_med_bp", "take_win", "take_mean_r", "pass_mean_bp", "default_gap_bp",
        "sess_t", "sess_p", "rank_ic", "rank_ic_t", "pass_only_ic",
        "train_gap_bp", "train_ic", "holdout_gap_bp", "holdout_ic",
        "vs_base_gap_delta_bp", "vs_base_ic_delta", "vs_base_added_bp", "vs_base_dropped_bp",
        "c1_bp", "c2_bp", "c3_bp", "c4_bp", "cost_usd", "avg_sec", "avg_dossier_chars", "prompt_sha", "hypothesis",
    ]
    csv_path = r / "registry.csv"
    with tempfile.NamedTemporaryFile("w", dir=r, suffix=".csv", delete=False, newline="") as tf:
        w = csv.DictWriter(tf, fieldnames=csv_cols)
        w.writeheader()
        if live_ref:
            o, tr, ho, cb = live_ref["overall"], live_ref["train"], live_ref["holdout"], live_ref["conviction_breakdown"]
            sc = o.get("session_clustered") or {}
            w.writerow({
                "name": "live", "variant": "live", "model": "live", "effort": "live", "fast": False, "include_side": False,
                "passes": o.get("passes"), "n": o.get("n"), "takes": o.get("takes"), "take_rate": o.get("take_rate"),
                "take_mean_bp": o.get("take_mean_bp"), "take_med_bp": o.get("take_med_bp"),
                "take_win": o.get("take_win"), "take_mean_r": o.get("take_mean_r"),
                "pass_mean_bp": o.get("pass_mean_bp"), "default_gap_bp": o.get("default_gap_bp"),
                "sess_t": sc.get("t"), "sess_p": sc.get("p_value"),
                "rank_ic": o.get("rank_ic"), "rank_ic_t": o.get("rank_ic_t"), "pass_only_ic": o.get("pass_only_ic"),
                "train_gap_bp": tr.get("default_gap_bp"), "train_ic": tr.get("rank_ic"),
                "holdout_gap_bp": ho.get("default_gap_bp"), "holdout_ic": ho.get("rank_ic"),
                "c1_bp": (cb.get("c1") or {}).get("mean_bp"), "c2_bp": (cb.get("c2") or {}).get("mean_bp"),
                "c3_bp": (cb.get("c3") or {}).get("mean_bp"), "c4_bp": (cb.get("c4") or {}).get("mean_bp"),
                "hypothesis": "Actual live Assay book on matched passes",
            })
        for e in entries_list:
            o, tr, ho, cb = e["overall"], e["train"], e["holdout"], e["conviction_breakdown"]
            sc = o.get("session_clustered") or {}
            pb = e.get("paired_vs_baseline") or {}
            rt = e["runtime"]
            w.writerow({
                "name": e["name"], "variant": e["variant"], "model": e["model"], "effort": e["effort"],
                "fast": e["fast"], "include_side": e["include_side"],
                "passes": o.get("passes"), "n": o.get("n"), "takes": o.get("takes"), "take_rate": o.get("take_rate"),
                "take_mean_bp": o.get("take_mean_bp"), "take_med_bp": o.get("take_med_bp"),
                "take_win": o.get("take_win"), "take_mean_r": o.get("take_mean_r"),
                "pass_mean_bp": o.get("pass_mean_bp"), "default_gap_bp": o.get("default_gap_bp"),
                "sess_t": sc.get("t"), "sess_p": sc.get("p_value"),
                "rank_ic": o.get("rank_ic"), "rank_ic_t": o.get("rank_ic_t"), "pass_only_ic": o.get("pass_only_ic"),
                "train_gap_bp": tr.get("default_gap_bp"), "train_ic": tr.get("rank_ic"),
                "holdout_gap_bp": ho.get("default_gap_bp"), "holdout_ic": ho.get("rank_ic"),
                "vs_base_gap_delta_bp": (pb.get("paired_gap_delta_bp") or {}).get("mean"),
                "vs_base_ic_delta": (pb.get("paired_ic_delta") or {}).get("mean"),
                "vs_base_added_bp": (pb.get("added_takes") or {}).get("mean_bp"),
                "vs_base_dropped_bp": (pb.get("dropped_takes") or {}).get("mean_bp"),
                "c1_bp": (cb.get("c1") or {}).get("mean_bp"), "c2_bp": (cb.get("c2") or {}).get("mean_bp"),
                "c3_bp": (cb.get("c3") or {}).get("mean_bp"), "c4_bp": (cb.get("c4") or {}).get("mean_bp"),
                "cost_usd": rt.get("cost_usd"), "avg_sec": rt.get("avg_sec"),
                "avg_dossier_chars": rt.get("avg_dossier_chars"),
                "prompt_sha": e.get("prompt_sha"), "hypothesis": e.get("hypothesis"),
            })
        tmp_csv = Path(tf.name)
    tmp_csv.replace(csv_path)

    # Human-readable LEADERBOARD.md
    md = format_leaderboard_md(registry)
    storage.atomic_write_text(r / "LEADERBOARD.md", md)
    return registry


def format_leaderboard_md(reg: dict) -> str:
    """Render a clean Markdown leaderboard from `build_registry()` output."""
    def _bp(v) -> str:
        return f"{v:+.1f}" if isinstance(v, (int, float)) else "—"

    def _ic(v) -> str:
        return f"{v:+.3f}" if isinstance(v, (int, float)) else "—"

    def _r(v) -> str:
        return f"{v:+.2f}R" if isinstance(v, (int, float)) else "—"

    lines = [
        "# Assay Judge Replay Leaderboard",
        "",
        f"- **Updated:** `{reg['generated_at']}` | **Baseline:** `{reg.get('baseline') or 'none'}` | **Train/Holdout Split:** `{reg['split_cutoff']}`",
        f"- **Structured files:** `data/replays/registry.json`, `data/replays/registry.csv`, per-experiment `data/replays/<name>/scorecard.json`",
        "",
        "## Overall Scorecard (Settled Verdicts, Exact 5m-Bar Stop Replay)",
        "",
        "| Experiment | Model / Effort | Takes | Take Mean | Mean R | Def Gap (net 25bp) | Sess p | Rank IC (t) | Δ vs Base (bp / IC) | Cost / Avg s |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if lv := reg.get("live"):
        o = lv["overall"]
        sc = o.get("session_clustered") or {}
        lines.append(
            f"| **live** *(actual)* | live | {o['takes']} ({o['take_rate']*100:.1f}%) | {_bp(o['take_mean_bp'])} | "
            f"{_r(o['take_mean_r'])} | {_bp(o['default_gap_bp'])} | {sc.get('p_value') or '—'} | "
            f"{_ic(o['rank_ic'])} ({o.get('rank_ic_t') or '—'}) | — | — |"
        )
    for e in reg["experiments"]:
        o = e["overall"]
        sc = o.get("session_clustered") or {}
        pb = e.get("paired_vs_baseline") or {}
        rt = e["runtime"]
        gp_d = (pb.get("paired_gap_delta_bp") or {}).get("mean")
        ic_d = (pb.get("paired_ic_delta") or {}).get("mean")
        delta_s = f"{_bp(gp_d)} / {_ic(ic_d)}" if e.get("baseline_name") else "baseline"
        cost_s = f"${rt['cost_usd']:.2f} / {rt['avg_sec']:.0f}s" if rt.get("avg_sec") else f"${rt['cost_usd']:.2f}"
        m_short = str(e.get("model") or "").replace("claude-", "")
        lines.append(
            f"| **{e['name']}** (`{e['variant']}`) | {m_short} / {e.get('effort')} | "
            f"{o['takes']} ({o['take_rate']*100:.1f}%) | {_bp(o['take_mean_bp'])} | {_r(o['take_mean_r'])} | "
            f"{_bp(o['default_gap_bp'])} | {sc.get('p_value') if sc.get('p_value') is not None else '—'} | "
            f"{_ic(o['rank_ic'])} ({o.get('rank_ic_t') or '—'}) | {delta_s} | {cost_s} |"
        )

    lines += [
        "",
        "## Conviction Curve & Train / Holdout Breakdown",
        "",
        "| Experiment | c1 | c2 | c3 | c4 | Train Gap / IC | Holdout Gap / IC | Added / Dropped vs Base |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for e in reg["experiments"]:
        cb = e["conviction_breakdown"]
        tr, ho = e["train"], e["holdout"]
        pb = e.get("paired_vs_baseline") or {}
        def _cb(k):
            b = cb.get(k)
            return f"{b['mean_bp']:+.0f} ({b['n']})" if b else "—"
        add_b = pb.get("added_takes") or {}
        drp_b = pb.get("dropped_takes") or {}
        ad_s = (f"+{add_b['n']}:{_bp(add_b.get('mean_bp'))} / -{drp_b.get('n', 0)}:{_bp(drp_b.get('mean_bp'))}"
                if e.get("baseline_name") else "—")
        lines.append(
            f"| **{e['name']}** | {_cb('c1')} | {_cb('c2')} | {_cb('c3')} | {_cb('c4')} | "
            f"{_bp(tr.get('default_gap_bp'))} / {_ic(tr.get('rank_ic'))} | "
            f"{_bp(ho.get('default_gap_bp'))} / {_ic(ho.get('rank_ic'))} | {ad_s} |"
        )

    lines += ["", "## Experiment Notes & Hypotheses", ""]
    for e in reg["experiments"]:
        hyp = e.get("hypothesis") or f"Variant `{e['variant']}`"
        flags = [f"side={e['include_side']}"]
        if e.get("include_micro"):
            flags.append("micro=True")
        if e.get("include_regime"):
            flags.append("regime=True")
        if e.get("include_market") is False:
            flags.append("no_market=True")
        if e.get("include_market_tape"):
            flags.append("tape=True")
        if e.get("include_peer"):
            flags.append("peer=True")
        if e.get("include_edgar"):
            flags.append("edgar=True")
        if e.get("include_options"):
            flags.append("options=True")
        if e.get("include_meridian"):
            flags.append("meridian=True")
        if e.get("stage2_model"):
            flags.append(f"s2={str(e['stage2_model']).replace('claude-', '')}/{e.get('stage2_effort') or e.get('effort')}")
        if e.get("chunk_size"):
            flags.append(f"chunk={e['chunk_size']}")
        if e.get("shuffle"):
            flags.append("shuffle=True")
        flags.append(f"fast={e['fast']}")
        lines.append(f"- **`{e['name']}`** (`{e['prompt_sha']}`, {', '.join(flags)}): {hyp}")
    return "\n".join(lines) + "\n"


def _proposal_to_draft_item(p: dict, cand: dict | None) -> dict:
    """Convert a validated proposal dict back into the exact raw draft JSON schema accepted by `fr paper propose`."""
    item: dict = {
        "candidate": p["name"],
        "rank": int(p["rank"]),
        "decision": p["decision"],
        "conviction": int(p["conviction"]),
        "p_win": int(p["p_win"]),
        "reason": str(p.get("reason") or "").strip(),
    }
    if p["decision"] == "take":
        item["reasoning"] = dict(p["reasoning"])
        item["wrong_if"] = str(p["wrong_if"]).strip()
        item["hedge_why"] = str(p["hedge_why"]).strip()
        item["plan"] = dict(p["plan"])
        if p.get("through_earnings"):
            item["through_earnings"] = str(p["through_earnings"]).strip()
        kind = (cand or {}).get("kind") or p.get("kind")
        if kind in ("stock", "etf"):
            longs, shorts = list(p.get("long") or []), list(p.get("short") or [])
            if longs and shorts:
                hedge_sym = shorts[0] if p["direction"] == "long" else longs[0]
                item["hedge"] = hedge_sym
            else:
                item["hedge"] = None
    else:
        pc = p.get("pass_case") if isinstance(p.get("pass_case"), dict) else {}
        why = item["reason"] or "below bar"
        item["pass_case"] = {
            "case_for": str(pc.get("case_for") or "compact").strip() or "compact",
            "case_against": str(pc.get("case_against") or why).strip() or why,
            "why_not": str(pc.get("why_not") or why).strip() or why,
        }
    return item


def judge_live_pass(slot: str, *, session: date | None = None, out_path: Path | None = None,
                    runner=None, engine: str = "jury") -> dict:
    """v9 live production judge (`fr paper judge <slot>`): pure 3-ballot permutation consensus (the jury, `meridian_v9`).

    1. Snapshots this pass's completed subagent reports into `journal/research/agents/<session>-<slot>.json`.
    2. Extracts point-in-time 5m microstructure features into `data/features/<session>-<slot>.json`.
    3. Runs the jury (3 parallel single-shot Sonnet 5.5 medium ballots in forward, shuffled, and reverse
       candidate orders; 3/3 unanimous TAKE consensus; `meridian_v9` rubric + PIT Meridian dossier, Market Context essay, `--micro`,
       `--regime`, lean 2,400-char single report per stock). Pass `engine="v7_chunk1"` for legacy 2-stage chunk1.
    4. Writes a ready-to-submit draft JSON (`data/pass-drafts/<slot>-judged.json`) compatible with `fr paper propose`.
    """
    from . import depth, features, jury

    now = datetime.now(NY)
    sess = session or proposals.pass_session(slot, now)
    sess_str = sess.isoformat()
    j = _repo_journal()
    sc_path = j / "screens" / "live" / f"{sess_str}-{slot}.json"
    if not sc_path.exists():
        raise FileNotFoundError(f"missing live screen for {sess_str}-{slot}: {sc_path} (run `fr screen --live {slot}` first)")
    screen = json.loads(sc_path.read_text())
    if not (screen.get("candidates") or []):
        dest = out_path or (passes.DRAFTS / f"{slot}-judged.json")
        draft_doc = {"session": sess_str, "pass": slot, "summary": "No screen candidates to judge.", "proposals": [], "reviews": []}
        storage.atomic_write_text(dest, json.dumps(draft_doc, indent=1, ensure_ascii=False) + "\n")
        return {"ok": True, "session": sess_str, "pass": slot, "path": str(dest), "verdicts": 0,
                "takes": [], "cost_usd": 0.0, "seconds": 0.0, "summary": draft_doc["summary"], "draft": draft_doc}

    # 1. Snapshot live subagent reports from the active Claude Code session if running inside a pass
    try:
        depth.keep_reports(sess, slot)
    except Exception as e:  # noqa: BLE001
        log.warning("live_judge_keep_reports_failed session=%s slot=%s error=%r", sess_str, slot, e)
    ag_path = j / "research" / "agents" / f"{sess_str}-{slot}.json"
    if not ag_path.exists():
        raise FileNotFoundError(
            f"no saved research agent reports for {sess_str}-{slot} ({ag_path}); "
            "wait for research agents to finish before running `fr paper judge`"
        )

    # 2. Ensure point-in-time 5m microstructure features exist for this pass
    try:
        features.extract_pass_features(sess_str, slot)
    except Exception as e:  # noqa: BLE001
        log.warning("live_judge_features_failed session=%s slot=%s error=%r", sess_str, slot, e)

    # 3. Run live judge engine (default: the jury, meridian_v9 3-ballot unanimous consensus)
    if engine == "v7_chunk1":
        res = judge_pass(
            sess_str,
            slot,
            rubric=VARIANTS["calibrated"]["rubric"],
            model="claude-sonnet-5-5",
            effort="medium",
            include_side=False,
            include_micro=True,
            include_regime=True,
            include_market=True,
            include_market_tape=False,
            include_peer=False,
            include_edgar=False,
            include_options=False,
            shuffle=False,
            compact=True,
            single_report=True,
            max_report_chars=FAST_REPORT_CHARS,
            max_market_chars=FAST_MARKET_CHARS,
            chunk_size=1,
            auto_repair=True,
            runner=runner,
        )
    else:
        res = jury.judge_live_jury(sess_str, slot, runner=runner)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or f"{engine} live judge failed")

    # 4. Write ready-to-submit draft JSON under data/pass-drafts/<slot>-judged.json
    screen = json.loads(sc_path.read_text())
    cand_map = {c["name"]: c for c in screen.get("candidates") or []}
    draft_props = [_proposal_to_draft_item(p, cand_map.get(p["name"])) for p in sorted(res["proposals"], key=lambda x: x["rank"])]
    draft_doc = {
        "session": sess_str,
        "pass": slot,
        "summary": res.get("summary") or "",
        "proposals": draft_props,
        "reviews": [],
    }
    dest = out_path or (passes.DRAFTS / f"{slot}-judged.json")
    storage.atomic_write_text(dest, json.dumps(draft_doc, indent=1, ensure_ascii=False) + "\n")
    return {
        "ok": True,
        "session": sess_str,
        "pass": slot,
        "path": str(dest),
        "verdicts": len(draft_props),
        "takes": [p for p in draft_props if p["decision"] == "take"],
        "cost_usd": res.get("cost_usd"),
        "seconds": res.get("seconds"),
        "summary": draft_doc["summary"],
        "draft": draft_doc,
    }


def run_shadow(session: str, slot: str, *, name: str = "shadow_v7_desk",
               variant: str = "calibrated_flat",
               model: str = DEFAULT_MODEL, effort: str = "medium",
               stage2_model: str = "claude-fable-5-2", stage2_effort: str = "high",
               root: Path | None = None, runner=None) -> dict:
    """Run the Asymmetric 2-Stage Desk (Sonnet chunk1 analysts -> Fable PM) in live shadow mode on one pass.

    Strictly read-only on `journal/`; saves results under `data/replays/<name>/passes/<session>-<slot>.json`
    so live v6 stays completely uninfluenced while v7 builds an out-of-sample shadow track record.
    """
    return run_experiment(
        name,
        variant=variant,
        model=model,
        effort=effort,
        stage2_model=stage2_model,
        stage2_effort=stage2_effort,
        passes_spec=f"{session}-{slot}",
        include_micro=True,
        include_regime=True,
        include_market=False,
        include_market_tape=True,
        include_peer=True,
        include_edgar=True,
        include_options=True,
        chunk_size=1,
        fast=True,
        hypothesis=f"Live shadow v7 desk: {model} chunk1 + tape/micro/regime/peer/edgar/options -> {stage2_model} PM",
        root=root,
        runner=runner,
    )

