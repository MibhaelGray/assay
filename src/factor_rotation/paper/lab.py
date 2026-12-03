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


def _score_subset(exp_name: str, pass_keys: set[str] | None, *, root: Path | None = None) -> dict[str, Any]:
    sc = replay.score_experiment(exp_name, compare="none", root=root)
    if not pass_keys:
        return sc["overall"]
    # Filter verdicts to pass_keys if subset requested (canary evaluation)
    rows = [r for r in sc.get("_rows") or [] if f"{r['session']}-{r['pass']}" in pass_keys]
    if not rows:
        return sc["overall"]
    takes = [r for r in rows if r["decision"] == "take" and r.get("ret_bp") is not None]
    passes_r = [r for r in rows if r["decision"] == "pass" and r.get("ret_bp") is not None]
    t_mean = sum(r["ret_bp"] for r in takes) / len(takes) if takes else 0.0
    p_mean = sum(r["ret_bp"] for r in passes_r) / len(passes_r) if passes_r else 0.0
    r_vals = [r["r_mult"] for r in takes if r.get("r_mult") is not None]
    mean_r = sum(r_vals) / len(r_vals) if r_vals else 0.0
    return {
        "takes": len(takes),
        "take_mean_bp": round(t_mean, 1),
        "mean_r": round(mean_r, 3),
        "def_gap_bp": round(t_mean - p_mean - 25.0, 1),
    }


def error_postmortem(exp_name: str, *, top_k: int = 8, root: Path | None = None) -> dict[str, Any]:
    """Extract worst losing takes and biggest missed winners from a replay experiment for targeted mutations."""
    rroot = _root(root)
    exp_dir = rroot / exp_name
    if not exp_dir.exists():
        raise FileNotFoundError(f"experiment not found: {exp_dir}")
    sc = replay.score_experiment(exp_name, compare="none", root=root)
    # Build detailed per-verdict lookup from pass JSONs + outcome cache
    cache = replay._load_outcome_cache(rroot)
    takes_list: list[dict[str, Any]] = []
    misses_list: list[dict[str, Any]] = []
    for pf in sorted((exp_dir / "passes").glob("*.json")):
        try:
            doc = json.loads(pf.read_text())
        except (OSError, ValueError):
            continue
        if not doc.get("ok"):
            continue
        sess, slot = doc["session"], doc["pass"]
        sc_path = replay._repo_journal() / "screens" / "live" / f"{sess}-{slot}.json"
        setup_map = {}
        dir_map = {}
        if sc_path.exists():
            try:
                sdoc = json.loads(sc_path.read_text())
                for c in sdoc.get("candidates") or []:
                    setup_map[c["name"]] = c.get("setup")
                    dir_map[c["name"]] = c.get("direction")
            except (OSError, ValueError):
                pass
        for p in doc.get("proposals") or []:
            cand = p["candidate"]
            key = f"{sess}|{slot}|{cand}"
            # Lookup cached outcome across standard plan keys if available
            ck_match = None
            for k, v in cache.items():
                if k.startswith(key + "|") and isinstance(v, dict) and v.get("settled"):
                    ck_match = v
                    break
            if not ck_match or ck_match.get("spread_ret") is None:
                continue
            ret_bp = round(float(ck_match["spread_ret"]) * 10_000.0, 1)
            stop_pct = abs(float(((p.get("plan") or {}).get("stop") or {}).get("spread_pct") or 5.0))
            r_mult = round((float(ck_match["spread_ret"]) * 100.0) / stop_pct, 2) if stop_pct > 0 else 0.0
            rec = {
                "pass": f"{sess}-{slot}",
                "candidate": cand,
                "setup": setup_map.get(cand) or "?",
                "direction": dir_map.get(cand) or "?",
                "conviction": p.get("conviction"),
                "p_win": p.get("p_win"),
                "ret_bp": ret_bp,
                "r_mult": r_mult,
                "reason": (p.get("reason") or "")[:140],
            }
            if p.get("decision") == "take":
                takes_list.append(rec)
            else:
                misses_list.append(rec)

    takes_list.sort(key=lambda x: x["ret_bp"])
    misses_list.sort(key=lambda x: x["ret_bp"], reverse=True)
    return {
        "experiment": exp_name,
        "overall": sc.get("overall") or {},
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
        hyp = it.get("hypothesis") or ""

        # Stage 1: Canary filter (8 passes, strictly <= sandbox_until)
        _emit(f"[Stage 1 Canary] {name} ({variant}, micro={it.get('micro')}, regime={it.get('regime')}, side={it.get('side')})")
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
            fast=True,
            hypothesis=hyp,
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        spent += float(r1.get("cost_usd") or 0.0)
        sc1 = replay.score_experiment(name, compare="none", root=root)["overall"]
        c_gap = float(sc1.get("default_gap_bp") if sc1.get("default_gap_bp") is not None else sc1.get("def_gap_bp", -999.0))
        c_r = float(sc1.get("take_mean_r") if sc1.get("take_mean_r") is not None else sc1.get("mean_r", -9.0))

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
            fast=True,
            hypothesis=hyp,
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        # Only incremental passes add cost beyond r1
        inc_cost = max(0.0, float(r2.get("cost_usd") or 0.0) - float(r1.get("cost_usd") or 0.0))
        spent += inc_cost
        sc2 = replay.score_experiment(name, compare="none", root=root)["overall"]
        f_gap = float(sc2.get("default_gap_bp") if sc2.get("default_gap_bp") is not None else sc2.get("def_gap_bp", -999.0))
        f_r = float(sc2.get("take_mean_r") if sc2.get("take_mean_r") is not None else sc2.get("mean_r", -9.0))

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
            shuffle=True,
            fast=True,
            hypothesis=f"Auto-shuffle gate for {name}",
            until=sandbox_until,
            root=root,
            runner=runner,
        )
        spent += float(r3.get("cost_usd") or 0.0)
        sc3 = replay.score_experiment(shuf_name, compare="none", root=root)["overall"]
        s_gap = float(sc3.get("default_gap_bp") if sc3.get("default_gap_bp") is not None else sc3.get("def_gap_bp", -999.0))
        s_r = float(sc3.get("take_mean_r") if sc3.get("take_mean_r") is not None else sc3.get("mean_r", -9.0))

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
            fast=True,
            hypothesis=f"ONE-SHOT LOCKED VAULT EXAM (> {vs['sandbox_until']}) for {out_name}",
            root=root,
            runner=runner,
        )

    _run_meta(v_exp, meta)
    _run_meta(v_base, base_meta)
    sc = replay.score_experiment(v_exp, compare=v_base, root=root)
    ov = sc["overall"]
    bo = (sc.get("comparison") or {}).get("baseline_overall") or {}
    c_gap = float(ov.get("default_gap_bp") if ov.get("default_gap_bp") is not None else ov.get("def_gap_bp", -999))
    b_gap = float(bo.get("default_gap_bp") if bo.get("default_gap_bp") is not None else bo.get("def_gap_bp", -999))
    c_r = float(ov.get("take_mean_r") if ov.get("take_mean_r") is not None else ov.get("mean_r", -9))
    b_r = float(bo.get("take_mean_r") if bo.get("take_mean_r") is not None else bo.get("mean_r", -9))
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
