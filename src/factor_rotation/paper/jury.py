"""The jury — 3-Ballot Permutation Self-Consistency Judge (live `fr paper judge`, shadow `fr replay jury`).

Live since v8 (2026-12-07); from v9 (2026-12-08 morning) it judges with the `meridian_v9` rubric
and the point-in-time Meridian primary dossier (`JURY_VARIANT`). The shadow names below keep their
original `v8` experiment identifiers.

Runs 3 independent single-shot `claude-sonnet-5-5` (medium) ballots in parallel across 3 distinct
candidate orderings (forward, seeded shuffle, exact reverse — 100% Fable-free, ~$0.72/pass, ~25s):
  - `shadow_v8_jury`: pure 3/3 unanimous consensus (eliminates list-order bias while preserving
    side-by-side pass calibration; +262 bp, +0.373 R, 66.7% win, +217 bp holdout on 23 settled passes)
  - `shadow_v8_jury_full`: 3/3 unanimous + deterministic pre-filter (drops baskets, stretched, pure
    breakouts, fading intraday open->close < -1% / first-30m < -0.5%) + default hedge rule (corr >= 0.45)

Strictly read-only on `journal/`; saves standard replay pass artifacts under `data/replays/` so both
shadow judges score cleanly in `registry.json` alongside live `v7`.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import journal, profiles, storage
from ..config import NY
from . import features, replay, rules

SMALLCAP_RUBRIC_ADDENDUM = """

Small-cap book adjustments ($250M–$2.5B Russell 2000 / IWM benchmark):
- **Benchmark & hedge:** Default fallback hedge is `IWM` (Russell 2000). Keep a sector/industry ETF hedge when `corr_60d >= 0.50`, `IWM` for broad market-beta small caps, or outright (`"hedge": null`) for truly idiosyncratic stories with weak ETF fit.
- **No-filing volume spikes:** If a candidate carries a `smallcap_warning` (heavy-volume up-spike with no primary SEC filing), treat it skeptically—unexplained small-cap spikes historically fade ~40–50 bp next session unless web research confirms a real, under-digested fundamental catalyst.
- **Biotech binary risk:** Candidates tagged `biotech: true` carry gap risk. Avoid pre-binary trial/FDA gambles inside the horizon; post-catalyst biotech repricings with clear data/disclosures and appropriate stop room are fine.
""".strip()


def _active_rubric(variant: str | None = None) -> str:
    base = replay.VARIANTS[variant or JURY_VARIANT]["rubric"]
    if profiles.is_smallcap():
        return base.replace("S&P 500 benchmark", "Russell 2000 / IWM benchmark") + "\n\n" + SMALLCAP_RUBRIC_ADDENDUM
    return base

JURY_MODEL = "claude-sonnet-5-5"
JURY_EFFORT = "medium"
JURY_VARIANT = "meridian_v9"
PREFILTER_DROP_SETUPS = frozenset({
    "stretched", "basket_stretched", "factor_stretched",
    "breakout", "basket_breakout", "basket_big_move", "peer_readthrough",
})


def _shadow_claude_runner(prompt: str, *, model: str, effort: str, timeout: int = replay.DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Use `FR_SHADOW_API_KEY` (Console API credits) when set, else fall back to OAuth via `replay._claude_runner`."""
    return replay._claude_runner(
        prompt, model=model, effort=effort, timeout=timeout,
        api_key=os.environ.get("FR_SHADOW_API_KEY") or None,
    )


def _run_one_ballot(
    session: str,
    slot: str,
    *,
    order_mode: str,
    header_md: str,
    cand_blocks: list[tuple[str, str]],
    screen: dict[str, Any],
    rubric: str,
    runner=None,
) -> dict[str, Any]:
    """Run one hermetic single-shot ballot in `forward`, `shuffle`, or `reverse` candidate order."""
    import random

    blocks = list(cand_blocks)
    if order_mode == "shuffle" and len(blocks) > 1:
        random.Random(f"jury|{session}|{slot}|shuf").shuffle(blocks)
    elif order_mode == "reverse" and len(blocks) > 1:
        blocks = list(reversed(blocks))

    body = replay._renumber_chunk_blocks(blocks)
    prompt = (
        f"{header_md}\n\n## Candidates\n\n{body}\n\n---\n\n## Judging Instructions\n\n"
        f"{rubric}\n\n{replay._COMPACT_SCHEMA_INSTRUCTIONS}"
    )
    call = runner or _shadow_claude_runner
    cand_names = [nm for nm, _ in blocks]
    cand_by_name = {c["name"]: c for c in screen.get("candidates") or []}
    last_err: Exception | None = None
    cost = 0.0
    for attempt in (1, 2):
        try:
            resp = call(prompt, model=JURY_MODEL, effort=JURY_EFFORT, timeout=replay.DEFAULT_TIMEOUT)
            cost += float(resp.get("cost_usd") or 0.0)
            raw = replay._extract_json(resp.get("text") or "")
            props = raw.get("proposals")
            if not isinstance(props, list):
                raise ValueError("missing proposals list")
            by_nm = {}
            for item in props:
                if isinstance(item, dict) and item.get("candidate") in cand_by_name:
                    by_nm[item["candidate"]] = item
            missing = [nm for nm in cand_names if nm not in by_nm]
            if missing:
                raise ValueError(f"missing {len(missing)} candidates: {missing[:5]}")
            return {"ok": True, "order": order_mode, "summary": raw.get("summary") or "", "by_name": by_nm, "cost_usd": cost}
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt == 1:
                prompt += f"\n\nYour previous reply failed ({e}). Return ONLY valid JSON covering all {len(cand_names)} candidates."
    return {"ok": False, "order": order_mode, "error": str(last_err), "cost_usd": cost}


def _load_micro(session: str, slot: str) -> dict[str, Any]:
    for base in (features.ROOT, journal.JOURNAL / "features"):
        p = base / f"{session}-{slot}.json"
        if p.exists():
            try:
                return json.loads(p.read_text()).get("features") or {}
            except (OSError, ValueError):
                return {}
    return {}


def _passes_v8_prefilter(cand: dict[str, Any], micro_row: dict[str, Any] | None) -> tuple[bool, str | None]:
    if cand.get("kind") == "basket":
        return False, "basket_filtered"
    if cand.get("setup") in PREFILTER_DROP_SETUPS:
        return False, f"setup_{cand.get('setup')}_filtered"
    if micro_row:
        sgn = 1.0 if cand.get("direction") == "long" else -1.0
        otc = micro_row.get("open_to_close_ret")
        f30 = micro_row.get("first_30m_ret")
        if otc is not None and float(otc) * sgn < -0.01:
            return False, f"fading_otc({float(otc)*sgn*100:+.1f}%)"
        if f30 is not None and float(f30) * sgn < -0.005:
            return False, f"fading_f30({float(f30)*sgn*100:+.1f}%)"
    return True, None


def _save_shadow_pass(
    exp_name: str,
    session: str,
    slot: str,
    proposals_out: list[dict[str, Any]],
    *,
    summary: str,
    cost_usd: float,
    seconds: float,
    hypothesis: str,
    root: Path | None = None,
) -> Path:
    exp_dir = replay._replay_root(root) / exp_name
    pass_dir = exp_dir / "passes"
    pass_dir.mkdir(parents=True, exist_ok=True)
    meta_path = exp_dir / "meta.json"
    if not meta_path.exists():
        meta = {
            "name": exp_name,
            "variant": JURY_VARIANT,
            "hypothesis": hypothesis,
            "model": JURY_MODEL,
            "effort": JURY_EFFORT,
            "include_side": False,
            "include_micro": True,
            "include_regime": True,
            "include_market": True,
            "compact": True,
            "single_report": True,
            "chunk_size": None,
            "created_at": datetime.now(NY).isoformat(timespec="seconds"),
        }
        storage.atomic_write_text(meta_path, json.dumps(meta, indent=1) + "\n")
    pass_doc = {
        "ok": True,
        "session": session,
        "pass": slot,
        "summary": summary,
        "proposals": proposals_out,
        "cost_usd": round(cost_usd, 4),
        "seconds": round(seconds, 1),
        "created_at": datetime.now(NY).isoformat(timespec="seconds"),
    }
    dest = pass_dir / f"{session}-{slot}.json"
    storage.atomic_write_text(dest, json.dumps(pass_doc, indent=1, ensure_ascii=False) + "\n")
    return dest


def run_shadow_jury(
    session: str,
    slot: str,
    *,
    include_meridian: bool = False,
    include_meridian_borrow: bool = False,
    variant: str | None = None,
    exp_name: str | None = None,
    save_full: bool = True,
    root: Path | None = None,
    runner=None,
) -> dict[str, Any]:
    """Run 3-ballot permutation consensus (`v8_jury` + `v8_jury_full`) in shadow mode on one pass."""
    t0 = time.monotonic()
    j = replay._repo_journal()
    sc_path = j / "screens" / "live" / f"{session}-{slot}.json"
    if not sc_path.exists():
        raise FileNotFoundError(f"missing live screen: {sc_path}")
    screen = json.loads(sc_path.read_text())
    cands = screen.get("candidates") or []
    if not cands:
        return {"ok": True, "session": session, "pass": slot, "jury_takes": [], "full_takes": [], "cost_usd": 0.0}

    header_md, cand_blocks, _ = replay.build_dossier_parts(
        session, slot,
        include_side=False, include_micro=True, include_regime=True,
        include_market=True, include_market_tape=False,
        include_peer=False, include_edgar=False, include_options=False,
        include_meridian=include_meridian,
        include_meridian_borrow=include_meridian_borrow,
        shuffle=False, max_report_chars=replay.FAST_REPORT_CHARS,
        max_market_chars=replay.FAST_MARKET_CHARS, single_report=True,
    )
    rubric = _active_rubric(variant)

    # Run all 3 orderings in parallel (~25s total wall time!)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        futs = [
            ex.submit(
                _run_one_ballot, session, slot,
                order_mode=mode, header_md=header_md, cand_blocks=cand_blocks,
                screen=screen, rubric=rubric, runner=runner,
            )
            for mode in ("forward", "shuffle", "reverse")
        ]
        ballots = [f.result() for f in futs]

    bad = [b for b in ballots if not b.get("ok")]
    if bad:
        raise RuntimeError(f"jury ballot failed: {bad[0].get('error')}")

    total_cost = sum(float(b.get("cost_usd") or 0.0) for b in ballots)
    elapsed = time.monotonic() - t0
    micro_syms = _load_micro(session, slot)

    jury_props: list[dict[str, Any]] = []
    full_props: list[dict[str, Any]] = []

    scored_items: list[tuple[int, float, dict[str, Any], list[dict[str, Any]]]] = []
    for c in cands:
        nm = c["name"]
        votes_list = [b["by_name"][nm] for b in ballots]
        n_take = sum(1 for v in votes_list if v.get("decision") == "take")
        avg_pwin = sum(float(v.get("p_win") or 45) for v in votes_list) / 3.0
        scored_items.append((n_take, avg_pwin, c, votes_list))

    # Rank strictly by (take votes desc, avg p_win desc, name asc)
    scored_items.sort(key=lambda x: (-x[0], -x[1], x[2]["name"]))

    for rank_i, (n_take, avg_pwin, c, votes_list) in enumerate(scored_items, 1):
        nm = c["name"]
        unanimous = n_take == 3
        ref_v = votes_list[0]  # forward ballot supplies reasoning/plan text
        def_plan = rules.default_plan(c)
        base_sides = rules._sides(c) or ([], [])
        plan = ref_v.get("plan") if unanimous and isinstance(ref_v.get("plan"), dict) else def_plan
        # Build canonical proposal dict compatible with replay.score_proposals
        def _make_prop(is_take: bool, reason_str: str, force_hedge: bool = False) -> dict[str, Any]:
            hdg = ref_v.get("hedge") if "hedge" in ref_v else c.get("hedge")
            if force_hedge:
                corr = ((c.get("hedge_fit") or {}).get("corr_60d"))
                if corr is not None and float(corr) >= 0.45 and c.get("hedge"):
                    hdg = c["hedge"]
                elif corr is not None and float(corr) < 0.45:
                    hdg = None
            long_legs, short_legs = list(base_sides[0]), list(base_sides[1])
            if c.get("kind") in ("stock", "etf", None):
                if c.get("direction") == "long":
                    long_legs, short_legs = [nm], ([hdg] if hdg else [])
                else:
                    long_legs, short_legs = ([hdg] if hdg else []), [nm]
            return {
                "id": f"{session}-{slot}-R{rank_i:02d}",
                "session": session,
                "pass": slot,
                "name": nm,
                "kind": c.get("kind", "stock"),
                "setup": c.get("setup"),
                "door": c.get("door"),
                "route": c.get("route"),
                "direction": c.get("direction"),
                "signal": {
                    "why": c.get("why"),
                    "chart": c.get("chart"),
                    "numbers": c.get("numbers") or {},
                    "hedge": c.get("hedge"),
                    "hedge_fit": c.get("hedge_fit"),
                    "next_earnings": c.get("next_earnings"),
                    "also": c.get("also") or [],
                },
                "long": long_legs,
                "short": short_legs,
                "hedge": hdg,
                "rank": rank_i,
                "ranked": len(scored_items),
                "decision": "take" if is_take else "pass",
                "conviction": 3 if is_take else (2 if n_take >= 1 else 1),
                "p_win": int(round(avg_pwin)),
                "jury_votes": n_take,
                "reason": reason_str,
                "plan": plan,
            }

        j_reason = f"[{n_take}/3 jury] {ref_v.get('reason') or ''}".strip()
        jury_props.append(_make_prop(unanimous, j_reason, force_hedge=False))

        ok_pre, drop_why = _passes_v8_prefilter(c, micro_syms.get(nm))
        f_take = unanimous and ok_pre
        f_reason = j_reason if ok_pre else f"[filtered:{drop_why}] {j_reason}"
        full_props.append(_make_prop(f_take, f_reason, force_hedge=True))

    summ = ballots[0].get("summary") or f"3-ballot jury ({session}-{slot})"
    sfx = "_meridian" if include_meridian else ""
    base_name = exp_name or f"shadow_v8_jury{sfx}"
    var_lbl = variant or JURY_VARIANT
    p_jury = _save_shadow_pass(
        base_name, session, slot, jury_props,
        summary=summ, cost_usd=total_cost, seconds=elapsed,
        hypothesis=f"{base_name}: 3x shuffled Sonnet 5.5 medium ({var_lbl}), pure 3/3 unanimous consensus (meridian={include_meridian}, borrow={include_meridian_borrow})",
        root=root,
    )
    p_full = None
    if save_full:
        full_name = f"{exp_name}_full" if exp_name else f"shadow_v8_jury_full{sfx}"
        p_full = _save_shadow_pass(
            full_name, session, slot, full_props,
            summary=summ, cost_usd=total_cost, seconds=elapsed,
            hypothesis=f"{full_name}: 3/3 unanimous + pre-filter gate + hedge rule ({var_lbl}, meridian={include_meridian}, borrow={include_meridian_borrow})",
            root=root,
        )

    return {
        "ok": True,
        "session": session,
        "pass": slot,
        "cost_usd": round(total_cost, 4),
        "seconds": round(elapsed, 1),
        "jury_path": str(p_jury),
        "full_path": str(p_full) if p_full else None,
        "jury_takes": [{"name": p["name"], "direction": p["direction"], "hedge": p["hedge"], "p_win": p["p_win"], "reason": p["reason"]}
                       for p in jury_props if p["decision"] == "take"],
        "full_takes": [{"name": p["name"], "direction": p["direction"], "hedge": p["hedge"], "p_win": p["p_win"], "reason": p["reason"]}
                       for p in full_props if p["decision"] == "take"],
    }


def _majority_hedge(votes_list: list[dict[str, Any]], default_hedge: str | None) -> tuple[str | None, dict[str, Any]]:
    """Pick the majority hedge choice across the 3 unanimous take ballots and return (hedge, matching_ballot)."""
    choices = [v.get("hedge") if "hedge" in v else default_hedge for v in votes_list]
    for idx, ch in enumerate(choices):
        if choices.count(ch) >= 2:
            return ch, votes_list[idx]
    return choices[0], votes_list[0]


def judge_live_jury(session: str, slot: str, *, runner=None) -> dict[str, Any]:
    """v9 live production judge: pure 3-ballot permutation consensus (`forward`, `shuffle`, `reverse`).

    Runs 3 independent hermetic single-shot Sonnet 5.5 (medium) ballots in parallel over the frozen pass
    dossier (`meridian_v9` rubric via `JURY_VARIANT`, PIT Meridian credit block and per-stock primary card,
    Market Context essay, `--micro`, `--regime`, 2,400-char lean single report).
    A candidate is TAKEN iff all 3 ballots vote `take` (3/3 unanimous consensus), eliminating list-order bias
    while preserving side-by-side pass calibration. Validates every verdict via `replay._validate_draft`.
    """
    t0 = time.monotonic()
    j = replay._repo_journal()
    sc_path = j / "screens" / "live" / f"{session}-{slot}.json"
    if not sc_path.exists():
        raise FileNotFoundError(f"missing live screen: {sc_path}")
    screen = json.loads(sc_path.read_text())
    cands = screen.get("candidates") or []
    if not cands:
        return {"ok": True, "proposals": [], "summary": "No screen candidates to judge.", "cost_usd": 0.0, "seconds": 0.0}

    header_md, cand_blocks, _ = replay.build_dossier_parts(
        session, slot,
        include_side=False, include_micro=True, include_regime=True,
        include_market=True, include_market_tape=False,
        include_peer=False, include_edgar=False, include_options=False,
        include_meridian=True, include_meridian_borrow=False,
        shuffle=False, max_report_chars=replay.FAST_REPORT_CHARS,
        max_market_chars=replay.FAST_MARKET_CHARS, single_report=True,
    )
    rubric = _active_rubric()
    # Live passes use the standard pass runner (`replay._claude_runner`, OAuth token) unless overridden.
    live_runner = runner or replay._claude_runner

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        futs = [
            ex.submit(
                _run_one_ballot, session, slot,
                order_mode=mode, header_md=header_md, cand_blocks=cand_blocks,
                screen=screen, rubric=rubric, runner=live_runner,
            )
            for mode in ("forward", "shuffle", "reverse")
        ]
        ballots = [f.result() for f in futs]

    bad = [b for b in ballots if not b.get("ok")]
    if bad:
        raise RuntimeError(f"jury ballot failed: {bad[0].get('error')}")

    total_cost = sum(float(b.get("cost_usd") or 0.0) for b in ballots)

    scored_items: list[tuple[int, float, float, dict[str, Any], list[dict[str, Any]]]] = []
    for c in cands:
        nm = c["name"]
        votes_list = [b["by_name"][nm] for b in ballots]
        n_take = sum(1 for v in votes_list if str(v.get("decision") or "").lower() == "take")
        avg_pwin = sum(float(v.get("p_win") or 45) for v in votes_list) / 3.0
        avg_rank = sum(float(v.get("rank") or len(cands)) for v in votes_list) / 3.0
        scored_items.append((n_take, avg_pwin, avg_rank, c, votes_list))

    # Rank strictly by (take votes desc, avg p_win desc, avg ballot rank asc, name asc)
    scored_items.sort(key=lambda x: (-x[0], -x[1], x[2], x[3]["name"]))

    raw_props: list[dict[str, Any]] = []
    for rank_i, (n_take, avg_pwin, _avg_rank, c, votes_list) in enumerate(scored_items, 1):
        nm = c["name"]
        unanimous = n_take == 3
        p_win_int = max(5, min(95, int(round(avg_pwin))))
        if unanimous:
            chosen_hedge, ref_v = _majority_hedge(votes_list, c.get("hedge"))
            # Merge the richest reasoning dict available across the 3 unanimous ballots
            base_reason = str(ref_v.get("reason") or "").strip() or "unanimous 3/3 jury take"
            reasoning: dict[str, str] = {}
            for fld in ("what_changed", "story", "chart", "coming", "case_against"):
                val = next(
                    (
                        str((v.get("reasoning") or {}).get(fld) or "").strip()
                        for v in (ref_v, *votes_list)
                        if isinstance(v.get("reasoning"), dict) and str((v.get("reasoning") or {}).get(fld) or "").strip()
                    ),
                    "",
                )
                reasoning[fld] = val or base_reason
            item: dict[str, Any] = {
                "candidate": nm,
                "rank": rank_i,
                "decision": "take",
                "conviction": 3,
                "p_win": p_win_int,
                "reason": f"[3/3 jury] {base_reason}".strip(),
                "reasoning": reasoning,
                "hedge": chosen_hedge,
            }
            for fld in ("wrong_if", "hedge_why", "plan", "through_earnings"):
                val = next((v.get(fld) for v in (ref_v, *votes_list) if v.get(fld)), None)
                if val is not None:
                    item[fld] = val
            if not item.get("plan"):
                item["plan"] = rules.default_plan(c)
            if not item.get("wrong_if"):
                item["wrong_if"] = f"Thesis breaks or catalyst reverses ({base_reason})"
            if not item.get("hedge_why"):
                item["hedge_why"] = (
                    f"Hedged with {chosen_hedge} per jury consensus."
                    if chosen_hedge
                    else "Outright per jury consensus (idiosyncratic setup)."
                )
        else:
            # Prefer a passing ballot's reason so the pass_case explains why it didn't reach unanimity
            pass_ref = next((v for v in votes_list if str(v.get("decision") or "").lower() != "take"), votes_list[0])
            base_why = str(pass_ref.get("reason") or "").strip() or "below unanimous 3/3 jury bar"
            item = {
                "candidate": nm,
                "rank": rank_i,
                "decision": "pass",
                "conviction": 2 if n_take >= 1 else 1,
                "p_win": p_win_int,
                "reason": f"[{n_take}/3 jury] {base_why}".strip(),
            }
            if isinstance(pass_ref.get("pass_case"), dict):
                item["pass_case"] = pass_ref["pass_case"]
        raw_props.append(item)

    summary = ballots[0].get("summary") or f"{JURY_VARIANT} 3-ballot consensus ({session}-{slot})"
    validated = replay._validate_draft(
        {"summary": summary, "proposals": raw_props},
        session, slot, screen, compact=True, auto_repair=True,
    )
    return {
        "ok": True,
        "summary": summary,
        "proposals": validated,
        "cost_usd": round(total_cost, 4),
        "seconds": round(time.monotonic() - t0, 1),
    }
