"""Autonomous Replay Lab + Locked Holdout Vault (`fr replay lab`).

Provides a low-touch, Karpathy-autoresearch-style experimentation loop on top of `paper/replay.py`:
  1. Hard guardrails: Sonnet 5.5 only (protects live Fable quota), live `journal/` & rules strictly read-only,
     hard USD budget cap per cycle, and strict sandbox/vault date split (`sandbox_until`).
  2. Cheap 2-stage funnel with zero wasted work:
       - Stage 1 (Canary): 8 stratified passes (~$1.80). Clear losers stop immediately.
       - Stage 2 (Full Sandbox): remaining settled passes <= `sandbox_until` (~$2.50 incremental via pass cache).
       - Stage 3 (Auto-Shuffle Gate): any new Sandbox champion automatically runs `--shuffle` to verify stability.
  3. Locked Holdout Vault (`session > sandbox_until`): never touched by `lab cycle`; only evaluated on explicit
     one-shot `fr replay lab vault <exp>` when promoting a finalist.
  4. Error postmortem (`fr replay lab errors <exp>`): extracts worst losing takes and biggest missed winners
     for targeted, error-driven hypothesis generation.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import storage
from ..config import NY
from . import replay

DEFAULT_SANDBOX_UNTIL = "2026-11-24"
DEFAULT_BUDGET_USD = 18.0
DEFAULT_BASELINE = "sonnet_v6"
LAB_MODEL = "claude-sonnet-5-5"


def _root(root: Path | None = None) -> Path:
    return root or replay.ROOT


def config_path(root: Path | None = None) -> Path:
    return _root(root) / "lab_config.json"


def queue_path(root: Path | None = None) -> Path:
    return _root(root) / "lab_queue.json"


def log_path(root: Path | None = None) -> Path:
    return _root(root) / "LAB_LOG.md"


def digest_path(root: Path | None = None) -> Path:
    return _root(root) / "LAB_DIGEST.md"


def vault_log_path(root: Path | None = None) -> Path:
    return _root(root) / "VAULT_LOG.md"


def load_config(root: Path | None = None) -> dict[str, Any]:
    p = config_path(root)
    default = {
        "sandbox_until": DEFAULT_SANDBOX_UNTIL,
        "baseline": DEFAULT_BASELINE,
        "model": LAB_MODEL,
        "default_budget_usd": DEFAULT_BUDGET_USD,
        "canary_gap_slack_bp": 35.0,
        "canary_r_slack": 0.04,
        "min_vault_passes": 6,
    }
    if p.exists():
        try:
            saved = json.loads(p.read_text())
            if isinstance(saved, dict):
                default.update(saved)
        except (OSError, ValueError):
            pass
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        storage.atomic_write_text(p, json.dumps(default, indent=2) + "\n")
    return default


def load_queue(root: Path | None = None) -> list[dict[str, Any]]:
    p = queue_path(root)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
        return list(data) if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_queue(items: list[dict[str, Any]], root: Path | None = None) -> None:
    p = queue_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    storage.atomic_write_text(p, json.dumps(items, indent=2) + "\n")


def enqueue(
    name: str,
    *,
    variant: str = "calibrated",
    prompt_file: str | None = None,
    micro: bool = False,
    regime: bool = False,
    side: bool = False,
    market: bool = True,
    market_tape: bool = False,
    peer: bool = False,
    edgar: bool = False,
    options: bool = False,
    meridian: bool = False,
    chunk_size: int | None = None,
    stage2_model: str | None = None,
    stage2_effort: str | None = None,
    effort: str = "medium",
    hypothesis: str = "",
    root: Path | None = None,
) -> dict[str, Any]:
    items = load_queue(root)
    if any(it.get("name") == name for it in items):
        raise ValueError(f"experiment {name!r} is already in lab_queue.json")
    entry: dict[str, Any] = {
        "name": name,
        "variant": variant,
        "prompt_file": prompt_file,
        "micro": bool(micro),
        "regime": bool(regime),
        "side": bool(side),
        "market": bool(market),
        "market_tape": bool(market_tape),
        "peer": bool(peer),
        "edgar": bool(edgar),
        "options": bool(options),
        "meridian": bool(meridian),
        "chunk_size": int(chunk_size) if chunk_size else None,
        "stage2_model": stage2_model,
        "stage2_effort": stage2_effort,
        "effort": effort,
        "hypothesis": hypothesis.strip(),
        "status": "pending",
        "added_at": datetime.now(NY).isoformat(timespec="seconds"),
    }
    items.append(entry)
    save_queue(items, root)
    return entry


def vault_status(root: Path | None = None) -> dict[str, Any]:
    cfg = load_config(root)
    cutoff = str(cfg["sandbox_until"])
    all_passes = replay.list_passes()
    sandbox_settled = [p for p in all_passes if p["session"] <= cutoff and p.get("settled_frac", 0.0) >= 0.80 and p["has_marks"]]
    vault_all = [p for p in all_passes if p["session"] > cutoff]
    vault_settled = [p for p in vault_all if p.get("settled_frac", 0.0) >= 0.80 and p["has_marks"]]
    vault_pending = [p for p in vault_all if not (p.get("settled_frac", 0.0) >= 0.80 and p["has_marks"])]
    return {
        "sandbox_until": cutoff,
        "sandbox_settled": len(sandbox_settled),
        "vault_settled": len(vault_settled),
        "vault_pending": len(vault_pending),
        "vault_total": len(vault_all),
        "ready": len(vault_settled) >= int(cfg.get("min_vault_passes", 6)),
        "min_vault_passes": int(cfg.get("min_vault_passes", 6)),
        "vault_settled_keys": [p["key"] for p in vault_settled],
    }


def current_champion(root: Path | None = None, *, model: str = LAB_MODEL) -> dict[str, Any] | None:
    """Return the best Sonnet sandbox experiment from registry.json (by default_gap_bp, requiring >= 15 passes)."""
    reg_p = _root(root) / "registry.json"
    if not reg_p.exists():
        return None
    try:
        reg = json.loads(reg_p.read_text())
    except (OSError, ValueError):
        return None
    exps = reg.get("experiments") or []
    best = None
    best_gap = -1e9
    for e in exps:
        if model and e.get("model") != model:
            continue
        nm = str(e.get("name", ""))
        if e.get("shuffle") or nm.endswith("_shuf") or nm.startswith("vault_"):
            continue
        ov = e.get("overall") or {}
        if int(ov.get("passes") or 0) < 15:
            continue
        gap = ov.get("default_gap_bp")
        if gap is None:
            continue
        if float(gap) > best_gap:
            best_gap = float(gap)
            best = {
                "name": nm,
                "model": e.get("model"),
                "variant": e.get("variant"),
                "passes": int(ov.get("passes") or 0),
                "takes": int(ov.get("takes") or 0),
                "def_gap_bp": float(gap),
                "mean_r": float(ov.get("take_mean_r") or 0.0),
                "rank_ic": float(ov.get("rank_ic") or 0.0),
            }
    return best


def _arm_metrics(sc: dict[str, Any], arm: str = "variant") -> dict[str, Any]:
    """Unwrap `replay.score_experiment()`'s `overall.{variant,baseline}` dict cleanly."""
    ov = sc.get("overall") or {}
    if isinstance(ov.get(arm), dict):
        return ov[arm]
    if arm == "variant":
        return ov
    return (sc.get("comparison") or {}).get("baseline_overall") or {}


def _metric_float(d: dict[str, Any], *keys: str, default: float) -> float:
    for k in keys:
        v = d.get(k)
        if v is not None:
            return float(v)
    return default


def error_postmortem(
    exp_name: str,
    *,
    top_k: int = 8,
    root: Path | None = None,
    include_vault: bool = False,
) -> dict[str, Any]:
    """Extract worst losing takes and biggest missed winners from a replay experiment for targeted mutations.

    Filters strictly to `session <= sandbox_until` by default so the Holdout Vault never leaks into lab error analysis.
    """
    cfg = load_config(root)
    sandbox_until = str(cfg["sandbox_until"])
    _, all_props = replay._load_experiment_proposals(exp_name, root=root)
    if not all_props:
        raise ValueError(f"experiment {exp_name!r} has no successful replayed passes to inspect")
    if include_vault:
        props = all_props
        excluded_vault = 0
    else:
        props = [p for p in all_props if str(p.get("session") or "") <= sandbox_until]
        excluded_vault = len(all_props) - len(props)
        if not props:
            raise ValueError(
                f"experiment {exp_name!r} has no sandbox passes <= {sandbox_until} "
                f"({excluded_vault} vault proposal(s) excluded)"
            )
    scored = replay.score_proposals(props, cache_root=root)
    overall = replay._summarize_arm(scored, settled_only=True)
    overall.pop("_pass_ics", None)

    takes_list: list[dict[str, Any]] = []
    misses_list: list[dict[str, Any]] = []
    for p, r in zip(props, scored):
        if r.get("plan_bps") is None or not r.get("plan_mature"):
            continue
        ret_bp = round(float(r["plan_bps"]), 1)
        r_mult = round(float(r["plan_r"]), 2) if r.get("plan_r") is not None else 0.0
        rec = {
            "pass": r["pass_key"],
            "candidate": r["name"],
            "setup": r.get("setup") or "?",
            "direction": r.get("direction") or "?",
            "conviction": r.get("conviction"),
            "p_win": r.get("p_win"),
            "rank": r.get("rank"),
            "ret_bp": ret_bp,
            "r_mult": r_mult,
            "reason": (p.get("reason") or "")[:140],
        }
        if r.get("decision") == "take":
            takes_list.append(rec)
        else:
            misses_list.append(rec)

    takes_list.sort(key=lambda x: x["ret_bp"])
    misses_list.sort(key=lambda x: x["ret_bp"], reverse=True)
    return {
        "experiment": exp_name,
        "sandbox_until": sandbox_until,
        "excluded_vault": excluded_vault,
        "overall": overall,
        "worst_takes": takes_list[:top_k],
        "biggest_missed_winners": misses_list[:top_k],
    }


def run_cycle(
    *,
    budget_usd: float | None = None,
    max_items: int = 5,
    root: Path | None = None,
    runner=None,
    on_status=None,
) -> dict[str, Any]:
    """Execute one budget-capped autonomous lab cycle over pending items in `lab_queue.json`."""
    cfg = load_config(root)
    budget = float(budget_usd if budget_usd is not None else cfg.get("default_budget_usd", DEFAULT_BUDGET_USD))
    sandbox_until = str(cfg["sandbox_until"])
    model = str(cfg.get("model") or LAB_MODEL)
    if "sonnet" not in model.lower():
        raise ValueError(f"lab guardrail: only Sonnet models allowed in autonomous lab, got {model!r}")

    items = load_queue(root)
    pending = [it for it in items if it.get("status") == "pending"][:max_items]
    champ = current_champion(root, model=model)
    champ_gap = float(champ["def_gap_bp"]) if champ and champ.get("def_gap_bp") is not None else 77.7
    champ_r = float(champ["mean_r"]) if champ and champ.get("mean_r") is not None else 0.17
    champ_name = champ["name"] if champ else str(cfg.get("baseline") or DEFAULT_BASELINE)

    spent = 0.0
    events: list[dict[str, Any]] = []

    def _emit(msg: str) -> None:
        if on_status:
            on_status(msg)

    for it in pending:
        if spent >= budget:
            _emit(f"Budget cap ${budget:.2f} reached (${spent:.2f} spent); stopping cycle.")
            break
        name = it["name"]
        pf = Path(it["prompt_file"]) if it.get("prompt_file") else None
        variant = it.get("variant") or "calibrated"
        effort = it.get("effort") or "medium"
        chunk_size = it.get("chunk_size")
        hyp = it.get("hypothesis") or ""

        # Stage 1: Canary filter (8 passes, strictly <= sandbox_until)
        chunk_tag = f", chunk_size={chunk_size}" if chunk_size else ""
        _emit(f"[Stage 1 Canary] {name} ({variant}, micro={it.get('micro')}, regime={it.get('regime')}, side={it.get('side')}{chunk_tag})")
        r1 = replay.run_experiment(
            name,
            variant=variant,
            prompt_file=pf,
            model=model,
            effort=effort,
            passes_spec="canary",
            include_side=bool(it.get("side")),
            include_micro=bool(it.get("micro")),
            include_regime=bool(it.get("regime")),
            include_market=bool(it.get("market", True)),
            include_market_tape=bool(it.get("market_tape")),
            include_peer=bool(it.get("peer")),
            include_edgar=bool(it.get("edgar")),
            include_options=bool(it.get("options")),
            include_meridian=bool(it.get("meridian")),
            stage2_model=it.get("stage2_model"),
            stage2_effort=it.get("stage2_effort"),
            chunk_size=chunk_size,
            fast=True,
            hypothesis=hyp,
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        spent += float(r1.get("cost_usd") or 0.0)
        sc1 = _arm_metrics(replay.score_experiment(name, compare=None, root=root), "variant")
        c_gap = _metric_float(sc1, "default_gap_bp", "def_gap_bp", default=-999.0)
        c_r = _metric_float(sc1, "take_mean_r", "mean_r", default=-9.0)

        gap_floor = champ_gap - float(cfg.get("canary_gap_slack_bp", 35.0))
        r_floor = champ_r - float(cfg.get("canary_r_slack", 0.04))
        if c_gap < gap_floor and c_r < r_floor:
            it["status"] = "canary_failed"
            it["canary_gap_bp"] = round(c_gap, 1)
            it["canary_mean_r"] = round(c_r, 3)
            it["finished_at"] = datetime.now(NY).isoformat(timespec="seconds")
            save_queue(items, root)
            events.append({"name": name, "outcome": "canary_failed", "gap_bp": round(c_gap, 1), "mean_r": round(c_r, 3)})
            _emit(f"  -> KILLED at Canary (gap {c_gap:+.1f}bp, {c_r:+.2f}R vs floor {gap_floor:+.1f}bp)")
            continue

        if spent >= budget:
            it["status"] = "canary_passed_awaiting_budget"
            save_queue(items, root)
            events.append({"name": name, "outcome": "canary_passed_budget_stop", "gap_bp": round(c_gap, 1), "mean_r": round(c_r, 3)})
            break

        # Stage 2: Full Sandbox (reuses 8 cached canary passes!)
        _emit(f"[Stage 2 Full Sandbox <= {sandbox_until}] {name} (Canary passed: {c_gap:+.1f}bp, {c_r:+.2f}R)")
        r2 = replay.run_experiment(
            name,
            variant=variant,
            prompt_file=pf,
            model=model,
            effort=effort,
            passes_spec="settled",
            include_side=bool(it.get("side")),
            include_micro=bool(it.get("micro")),
            include_regime=bool(it.get("regime")),
            include_market=bool(it.get("market", True)),
            include_market_tape=bool(it.get("market_tape")),
            include_peer=bool(it.get("peer")),
            include_edgar=bool(it.get("edgar")),
            include_options=bool(it.get("options")),
            include_meridian=bool(it.get("meridian")),
            stage2_model=it.get("stage2_model"),
            stage2_effort=it.get("stage2_effort"),
            chunk_size=chunk_size,
            fast=True,
            hypothesis=hyp,
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        # Only incremental passes add cost beyond r1
        inc_cost = max(0.0, float(r2.get("cost_usd") or 0.0) - float(r1.get("cost_usd") or 0.0))
        spent += inc_cost
        sc2 = _arm_metrics(replay.score_experiment(name, compare=None, root=root), "variant")
        f_gap = _metric_float(sc2, "default_gap_bp", "def_gap_bp", default=-999.0)
        f_r = _metric_float(sc2, "take_mean_r", "mean_r", default=-9.0)

        beats_champ = (f_gap > champ_gap) or (f_gap >= champ_gap - 10.0 and f_r > champ_r + 0.02)
        if not beats_champ:
            it["status"] = "sandbox_lost"
            it["gap_bp"] = round(f_gap, 1)
            it["mean_r"] = round(f_r, 3)
            it["finished_at"] = datetime.now(NY).isoformat(timespec="seconds")
            save_queue(items, root)
            events.append({"name": name, "outcome": "sandbox_lost", "gap_bp": round(f_gap, 1), "mean_r": round(f_r, 3)})
            _emit(f"  -> Finished Sandbox ({f_gap:+.1f}bp, {f_r:+.2f}R) — below champion {champ_name} ({champ_gap:+.1f}bp)")
            continue

        # Stage 3: Auto-Shuffle Stability Gate
        shuf_name = f"{name}_shuf"
        _emit(f"[Stage 3 Auto-Shuffle Gate] {name} BEAT champion ({f_gap:+.1f}bp > {champ_gap:+.1f}bp)! Running {shuf_name}...")
        r3 = replay.run_experiment(
            shuf_name,
            variant=variant,
            prompt_file=pf,
            model=model,
            effort=effort,
            passes_spec="settled",
            include_side=bool(it.get("side")),
            include_micro=bool(it.get("micro")),
            include_regime=bool(it.get("regime")),
            include_market=bool(it.get("market", True)),
            include_market_tape=bool(it.get("market_tape")),
            include_peer=bool(it.get("peer")),
            include_edgar=bool(it.get("edgar")),
            include_options=bool(it.get("options")),
            include_meridian=bool(it.get("meridian")),
            stage2_model=it.get("stage2_model"),
            stage2_effort=it.get("stage2_effort"),
            chunk_size=chunk_size,
            shuffle=True,
            fast=True,
            hypothesis=f"Auto-shuffle gate for {name}",
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        spent += float(r3.get("cost_usd") or 0.0)
        sc3 = _arm_metrics(replay.score_experiment(shuf_name, compare=None, root=root), "variant")
        s_gap = _metric_float(sc3, "default_gap_bp", "def_gap_bp", default=-999.0)
        s_r = _metric_float(sc3, "take_mean_r", "mean_r", default=-9.0)

        passed_shuf = s_gap >= max(100.0, f_gap * 0.65)
        it["status"] = "champion_verified" if passed_shuf else "shuffle_failed"
        it["gap_bp"] = round(f_gap, 1)
        it["mean_r"] = round(f_r, 3)
        it["shuf_gap_bp"] = round(s_gap, 1)
        it["shuf_mean_r"] = round(s_r, 3)
        it["finished_at"] = datetime.now(NY).isoformat(timespec="seconds")
        save_queue(items, root)
        events.append({
            "name": name,
            "outcome": it["status"],
            "gap_bp": round(f_gap, 1),
            "mean_r": round(f_r, 3),
            "shuf_gap_bp": round(s_gap, 1),
            "shuf_mean_r": round(s_r, 3),
        })
        if passed_shuf:
            champ_name, champ_gap, champ_r = name, f_gap, f_r
            _emit(f"  -> NEW VERIFIED CHAMPION: {name} ({f_gap:+.1f}bp, shuffle {s_gap:+.1f}bp)")
        else:
            _emit(f"  -> FAILED shuffle stability ({f_gap:+.1f}bp -> {s_gap:+.1f}bp)")

    # Rebuild leaderboard and write 5-line executive digest
    if events:
        replay.build_registry(baseline=str(cfg.get("baseline") or DEFAULT_BASELINE), root=root)
    new_champ = current_champion(root, model=model)
    vs = vault_status(root)
    now_str = datetime.now(NY).strftime("%Y-%m-%d %H:%M ET")
    n_killed = sum(1 for e in events if e["outcome"] in ("canary_failed", "sandbox_lost", "shuffle_failed"))
    n_won = sum(1 for e in events if e["outcome"] == "champion_verified")
    champ_line = (
        f"`{new_champ['name']}` ({new_champ['def_gap_bp']:+.1f} bp gap, {new_champ['mean_r']:+.2f}R, IC {new_champ['rank_ic']:+.3f})"
        if new_champ else "none yet"
    )
    min_v = vs["min_vault_passes"]
    vault_state = "READY for one-shot exam" if vs["ready"] else f"waiting for {min_v}+ settled passes"
    digest_lines = [
        f"# Replay Lab Digest — {now_str}",
        f"- **Ran:** {len(events)} ideas (${spent:.2f} / ${budget:.2f} budget, Sonnet 5.5 only) — **{n_won} new verified champion, {n_killed} rejected.**",
        f"- **Current Sandbox #1 (`<= {sandbox_until}`):** {champ_line}",
        f"- **Locked Holdout Vault (`> {sandbox_until}`):** {vs['vault_settled']} settled / {vs['vault_pending']} pending ({vault_state})",
        f"- **Queue remaining:** {sum(1 for it in items if it.get('status') == 'pending')} pending",
    ]
    digest_md = "\n".join(digest_lines) + "\n"
    storage.atomic_write_text(digest_path(root), digest_md)

    lp = log_path(root)
    prev_log = lp.read_text() if lp.exists() else "# Assay Autonomous Replay Lab Log\n\n"
    entry_md = f"## {now_str} (${spent:.2f})\n" + "\n".join(
        f"- `{e['name']}`: **{e['outcome']}** (gap {e['gap_bp']:+.1f}bp, {e['mean_r']:+.2f}R"
        + (f", shuffle {e['shuf_gap_bp']:+.1f}bp)" if "shuf_gap_bp" in e else ")")
        for e in events
    ) + "\n\n"
    storage.atomic_write_text(lp, prev_log + entry_md)

    return {
        "spent_usd": round(spent, 2),
        "budget_usd": budget,
        "events": events,
        "champion": new_champ,
        "vault": vs,
        "digest": digest_md,
    }


def run_vault_exam(
    exp_name: str,
    *,
    baseline: str | None = None,
    force: bool = False,
    root: Path | None = None,
    runner=None,
) -> dict[str, Any]:
    """One-shot blind exam of a finalist vs baseline on the untouched Holdout Vault (`session > sandbox_until`)."""
    cfg = load_config(root)
    vs = vault_status(root)
    if not vs["ready"] and not force:
        raise ValueError(
            f"Holdout Vault has only {vs['vault_settled']} settled passes > {vs['sandbox_until']} "
            f"(need {vs['min_vault_passes']}; {vs['vault_pending']} still settling). Pass --force to override."
        )
    rroot = _root(root)
    meta_p = rroot / exp_name / "meta.json"
    if not meta_p.exists():
        raise FileNotFoundError(f"missing experiment metadata: {meta_p}")
    meta = json.loads(meta_p.read_text())
    base_name = baseline or str(cfg.get("baseline") or DEFAULT_BASELINE)
    base_meta = json.loads((rroot / base_name / "meta.json").read_text())

    vault_keys = ",".join(vs["vault_settled_keys"])
    v_exp = f"vault_{exp_name}"
    v_base = f"vault_{base_name}"
    model = str(cfg.get("model") or LAB_MODEL)

    # Run challenger and baseline on the exact untouched vault passes
    def _run_meta(out_name: str, m: dict[str, Any]) -> dict[str, Any]:
        v = str(m.get("variant") or "v6")
        pf = None
        if v.startswith("file:"):
            cand_p = rroot / "prompts" / v.split(":", 1)[1]
            if cand_p.exists():
                pf = cand_p
        return replay.run_experiment(
            out_name,
            variant="v6" if pf else v,
            prompt_file=pf,
            model=model,
            effort=str(m.get("effort") or "medium"),
            passes_spec=vault_keys,
            include_side=bool(m.get("include_side")),
            include_micro=bool(m.get("include_micro")),
            include_regime=bool(m.get("include_regime")),
            include_market=bool(m.get("include_market", True)),
            include_market_tape=bool(m.get("include_market_tape")),
            include_peer=bool(m.get("include_peer")),
            include_edgar=bool(m.get("include_edgar")),
            include_options=bool(m.get("include_options")),
            include_meridian=bool(m.get("include_meridian")),
            stage2_model=m.get("stage2_model"),
            stage2_effort=m.get("stage2_effort"),
            chunk_size=m.get("chunk_size"),
            fast=True,
            hypothesis=f"ONE-SHOT LOCKED VAULT EXAM (> {vs['sandbox_until']}) for {out_name}",
            root=root,
            runner=runner,
        )

    _run_meta(v_exp, meta)
    _run_meta(v_base, base_meta)
    sc = replay.score_experiment(v_exp, compare=v_base, root=root)
    ov = _arm_metrics(sc, "variant")
    bo = _arm_metrics(sc, "baseline")
    c_gap = _metric_float(ov, "default_gap_bp", "def_gap_bp", default=-999.0)
    b_gap = _metric_float(bo, "default_gap_bp", "def_gap_bp", default=-999.0)
    c_r = _metric_float(ov, "take_mean_r", "mean_r", default=-9.0)
    b_r = _metric_float(bo, "take_mean_r", "mean_r", default=-9.0)
    promoted = c_gap > b_gap and c_r >= b_r

    vp = vault_log_path(root)
    prev = vp.read_text() if vp.exists() else "# Assay Locked Holdout Vault Exams\n\n"
    now_str = datetime.now(NY).strftime("%Y-%m-%d %H:%M ET")
    rec = (
        f"## {now_str}: `{exp_name}` vs `{base_name}` ({vs['vault_settled']} vault passes > {vs['sandbox_until']})\n"
        f"- **Challenger (`{v_exp}`):** {ov.get('takes')} takes, mean {ov.get('take_mean_bp')}bp, "
        f"{c_r:+.2f}R, def gap {c_gap:+.1f}bp, IC {ov.get('rank_ic')}\n"
        f"- **Baseline (`{v_base}`):** {bo.get('takes')} takes, mean {bo.get('take_mean_bp')}bp, "
        f"{b_r:+.2f}R, def gap {b_gap:+.1f}bp, IC {bo.get('rank_ic')}\n"
        f"- **Verdict:** **{'PASS — Ready for live promotion' if promoted else 'FAIL — Keep exploring'}**\n\n"
    )
    storage.atomic_write_text(vp, prev + rec)
    return {
        "challenger": v_exp,
        "baseline": v_base,
        "vault_passes": vs["vault_settled"],
        "challenger_overall": ov,
        "baseline_overall": bo,
        "promoted": promoted,
    }
