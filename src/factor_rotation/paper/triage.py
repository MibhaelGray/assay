"""Stage-0 Filing & Event Triage (`fr triage`): cheap, zero-tool pre-filter between wide hits and deep research.

Architecture:
  Wide Hit List (40–100 raw hits)
    -> Deterministic pre-filter (kills exhausted chases & untradeable hard-to-borrow shorts)
    -> Single ultra-cheap Claude call (Sonnet 5.5 low / Haiku, ~$0.10 total) reading pre-fetched
       SEC Exhibit 99.1 snippets + 1-line micro/regime/peer/side/options facts
    -> Dynamic high-signal shortlist (0–25 names; zero dead-day padding!)

Live v6 passes never call this unless explicitly enabled; everything stays strictly offline/zero-tool.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .. import journal, storage
from ..config import NY
from . import options, packets, replay, side

log = logging.getLogger(__name__)

DEFAULT_TRIAGE_MODEL = "claude-sonnet-5-5"
DEFAULT_TRIAGE_EFFORT = "low"
MAX_BORROW_FEE_SHORT = 30.0  # % annual IBKR borrow fee ceiling for short candidates
MAX_EXHAUSTED_ATR_PCTL = 90.0
MAX_EXHAUSTED_5D_ATR = 2.5

_TRIAGE_SYSTEM = (
    "You are Stage-0 Event Triage for an equity swing-trading desk (5-session horizon). "
    "You are running offline with zero tools. Your sole job is to separate genuine, unpriced "
    "catalysts and structural dislocations from boilerplate filings, routine noise, and already-exhausted chases. "
    "Return ONLY valid JSON—no markdown fences or prose."
)

_TRIAGE_SCHEMA = """
Evaluate EVERY candidate below and return ONLY valid JSON:
{
  "triage": [
    {
      "candidate": "<exact candidate name>",
      "keep": true,
      "priority": 5,
      "catalyst_real": true,
      "already_priced_in": false,
      "why": "<=15 words explaining keep or drop"
    }
  ]
}
Rules:
1. Include every listed candidate once with exact `candidate` name.
2. `priority` is integer 1 (noise/drop) to 5 (standout fresh catalyst/dislocation).
3. Set `keep: true` ONLY when there is a real catalyst, earnings/guidance surprise, forced-flow event,
   short-squeeze setup, or confirmed high-volume institutional move that is NOT already exhausted.
4. DROP boilerplate 8-Ks (routine credit amendments, bylaw tweaks, director retirements with no move),
   stale multi-day chases (elevated ATR pctl >= 85% + big 5d pre-run in signal direction), and unexplained chart noise.
5. Zero quota: if a tape has only 4 real catalysts, keep ONLY 4. If 20 are real, keep 20.
""".strip()


def _parse_pctl_and_atr(regime_line: str) -> tuple[float | None, float | None]:
    pctl = atr_pct = None
    if m := re.search(r"60d ATR pctl (\d+)%", regime_line):
        pctl = float(m.group(1))
    if m := re.search(r"ATR ([0-9.]+)%/d", regime_line):
        atr_pct = float(m.group(1))
    return pctl, atr_pct


def _parse_5d_prerun(peer_line: str) -> float | None:
    if m := re.search(r"pre-run 5d ([+-]?[0-9.]+)%", peer_line):
        return float(m.group(1))
    return None


def deterministic_prefilter(
    candidates: list[dict],
    session: str,
    *,
    side_syms: dict[str, dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Fast zero-cost filter dropping exhausted chases and unborrowable shorts before any LLM call."""
    kept: list[dict] = []
    dropped: list[dict] = []
    s_map = side_syms or {}

    for c in candidates:
        nm = c["name"]
        direction = c.get("direction") or "long"
        kind = c.get("kind") or "stock"
        reason = None

        if direction == "short" and kind == "stock":
            bf = ((s_map.get(nm) or {}).get("facts") or {}).get("borrow_fee")
            if bf is not None and float(bf) >= MAX_BORROW_FEE_SHORT:
                reason = f"hard-to-borrow short (IBKR fee {float(bf):.1f}% >= {MAX_BORROW_FEE_SHORT:g}%)"

        if reason is None and kind in ("stock", "etf"):
            rline = replay._format_regime_facts(nm, session)
            pline = replay._format_peer_facts(nm, c.get("hedge"), session)
            pctl, atr_pct = _parse_pctl_and_atr(rline)
            r5 = _parse_5d_prerun(pline)
            if pctl is not None and atr_pct and atr_pct > 0 and r5 is not None:
                signed_atr_run = (r5 if direction == "long" else -r5) / atr_pct
                if pctl >= MAX_EXHAUSTED_ATR_PCTL and signed_atr_run >= MAX_EXHAUSTED_5D_ATR:
                    reason = (
                        f"exhausted chase (60d ATR pctl {pctl:.0f}%, 5d pre-run {r5:+.1f}% = "
                        f"{signed_atr_run:+.1f} ATR in {direction} direction)"
                    )

        if reason:
            dropped.append({"candidate": nm, "setup": c.get("setup"), "direction": direction, "reason": reason})
        else:
            kept.append(c)
    return kept, dropped


def _packet_snippet(session: str, slot: str, name: str, max_chars: int = 500) -> str:
    """Read the opening snippet of a pre-fetched SEC packet (`data/pass-packets/<session>-<slot>/<name>.md`) if present."""
    p = Path("data/pass-packets") / f"{session}-{slot}" / f"{packets._safe_name(name)}.md"
    if not p.exists():
        return ""
    try:
        txt = p.read_text().strip()
    except OSError:
        return ""
    if not txt:
        return ""
    return txt[:max_chars].replace("\n", " ").strip()


def triage_hits(
    candidates: list[dict],
    session: str,
    slot: str,
    *,
    max_keep: int = 25,
    model: str = DEFAULT_TRIAGE_MODEL,
    effort: str = DEFAULT_TRIAGE_EFFORT,
    timeout: int = 5 * 60,
    runner=None,
) -> dict[str, Any]:
    """Run Stage-0 deterministic + cheap-LLM event triage over a wide candidate hit list."""
    sd = date.fromisoformat(session)
    side_syms = ((side.load(sd) or {}).get("symbols")) or {}
    opt_syms = ((options.load(sd) or {}).get("symbols")) or {}

    micro_syms: dict[str, dict] = {}
    for base_dir in (Path("data/features"), journal.JOURNAL / "features"):
        mp = base_dir / f"{session}-{slot}.json"
        if mp.exists():
            try:
                micro_syms = (json.loads(mp.read_text()) or {}).get("features") or {}
                break
            except (OSError, ValueError):
                pass

    survivors, pre_dropped = deterministic_prefilter(candidates, session, side_syms=side_syms)
    if not survivors:
        return {
            "session": session,
            "pass": slot,
            "input_count": len(candidates),
            "prefilter_dropped": pre_dropped,
            "kept": [],
            "triage_dropped": [],
            "cost_usd": 0.0,
        }

    tape = replay._format_market_tape(session)
    rows_md = []
    by_name = {c["name"]: c for c in survivors}
    for idx, c in enumerate(survivors, 1):
        nm = c["name"]
        bits = [
            f"{idx}. `{nm}` ({c.get('kind', 'stock')} | {c.get('setup')} | {c.get('direction')} | tier {c.get('screen_tier', '?')})",
            f"   Trigger: {c.get('why') or ''}",
        ]
        if nm in micro_syms and (mt := replay._format_micro_facts(micro_syms[nm])):
            bits.append(f"   Micro: {mt}")
        if c.get("kind") in ("stock", "etf", None):
            if rt := replay._format_regime_facts(nm, session):
                bits.append(f"   Regime: {rt}")
            if pt := replay._format_peer_facts(nm, c.get("hedge"), session):
                bits.append(f"   Peer: {pt}")
            if et := replay._format_edgar_facts(nm, session):
                bits.append(f"   SEC(14d): {et}")
        if nm in opt_syms and (ot := options.format_options_line((opt_syms[nm] or {}).get("facts") or {})):
            bits.append(f"   Options: {ot}")
        if nm in side_syms and (st := replay._format_side_facts((side_syms[nm] or {}).get("facts") or {})):
            bits.append(f"   Side: {st}")
        if pkt := _packet_snippet(session, slot, nm):
            bits.append(f"   Packet excerpt: {pkt}")
        rows_md.append("\n".join(bits))

    prompt = (
        f"# Stage-0 Event Triage — {session} ({slot} pass, {len(survivors)} hits)\n\n"
        + (f"{tape}\n\n" if tape else "")
        + "\n".join(rows_md)
        + f"\n\n---\n\n{_TRIAGE_SCHEMA}"
    )

    call = runner or (lambda pr, **kw: replay._claude_runner(pr, **kw))
    resp = call(prompt, model=model, effort=effort, timeout=timeout)
    raw = replay._extract_json(resp.get("text") or "")
    items = raw.get("triage")
    if not isinstance(items, list):
        raise ValueError("triage reply missing 'triage' list")

    decisions: dict[str, dict] = {}
    for it in items:
        if isinstance(it, dict) and it.get("candidate") in by_name:
            decisions[it["candidate"]] = it

    kept_pairs: list[tuple[int, dict]] = []
    triage_dropped: list[dict] = []
    for c in survivors:
        nm = c["name"]
        d = decisions.get(nm)
        if d is None:
            # Never silently lose an omitted candidate; keep at neutral priority 3
            kept_pairs.append((3, {**c, "triage": {"keep": True, "priority": 3, "why": "not returned by triage"}}))
            continue
        keep = bool(d.get("keep"))
        prio = int(d.get("priority") or (3 if keep else 1))
        meta = {
            "keep": keep,
            "priority": prio,
            "catalyst_real": bool(d.get("catalyst_real")),
            "already_priced_in": bool(d.get("already_priced_in")),
            "why": str(d.get("why") or "")[:160],
        }
        if keep:
            kept_pairs.append((prio, {**c, "triage": meta}))
        else:
            triage_dropped.append({"candidate": nm, "setup": c.get("setup"), "direction": c.get("direction"), **meta})

    kept_pairs.sort(key=lambda x: (-x[0], x[1].get("screen_tier", 9)))
    kept_final = [c for _, c in kept_pairs[:max_keep]]
    overflow = [
        {"candidate": c["name"], "setup": c.get("setup"), "direction": c.get("direction"), "why": "below max_keep cap"}
        for _, c in kept_pairs[max_keep:]
    ]
    return {
        "session": session,
        "pass": slot,
        "model": model,
        "effort": effort,
        "at": datetime.now(NY).isoformat(timespec="seconds"),
        "input_count": len(candidates),
        "prefilter_dropped": pre_dropped,
        "kept": kept_final,
        "triage_dropped": triage_dropped + overflow,
        "cost_usd": round(float(resp.get("cost_usd") or 0.0), 4),
    }


def triage_pass(session: str, slot: str, *, max_keep: int = 25, max_hits: int = 80,
                model: str = DEFAULT_TRIAGE_MODEL, effort: str = DEFAULT_TRIAGE_EFFORT,
                out_dir: Path | None = None, runner=None) -> dict[str, Any]:
    """Load wide hits (`journal/screens/hits/<session>-<slot>.json.gz` or live screen) and run Stage-0 triage."""
    hpath = journal.JOURNAL / "screens" / "hits" / f"{session}-{slot}.json.gz"
    spath = journal.JOURNAL / "screens" / "live" / f"{session}-{slot}.json"
    cands: list[dict] = []
    if hpath.exists():
        with gzip.open(hpath, "rt") as f:
            hdoc = json.loads(f.read())
        raw_hits = [
            h for h in (hdoc.get("hits") or [])
            if h.get("status") not in ("overnight_spread", "in_book", "judged_recently", "earnings_next_session", "in_basket")
            and h.get("setup") not in ("stretched", "basket_stretched", "factor_stretched", "basket_big_move", "basket_breakout")
        ]
        # Deduplicate by name preserving top rank
        seen: set[str] = set()
        for h in raw_hits:
            nm = h.get("name")
            if nm and nm not in seen:
                seen.add(nm)
                cands.append(h)
                if len(cands) >= max_hits:
                    break
    elif spath.exists():
        sdoc = json.loads(spath.read_text())
        cands = list(sdoc.get("candidates") or [])[:max_hits]
    else:
        raise FileNotFoundError(f"missing hits or live screen for {session}-{slot}")

    res = triage_hits(cands, session, slot, max_keep=max_keep, model=model, effort=effort, runner=runner)
    dest_dir = out_dir or Path("data/triage")
    dest = dest_dir / f"{session}-{slot}.json"
    storage.atomic_write_text(dest, json.dumps(res, indent=1, default=journal._json_default) + "\n")
    res["path"] = str(dest)
    return res
