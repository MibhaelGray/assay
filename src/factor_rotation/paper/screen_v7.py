"""v7 Smart Hit-List, Quant Pre-Ranker, Dynamic Catalyst-First Sizing, and New High-Alpha Doors (`fr screen --v7`).

Upgrades candidate generation without altering live v6 (`screen.py`):
  1. New High-Alpha Doors layered on top of the screen:
       - `squeeze_catalyst`: crowded short (`short_pct_float >= 12%` or `days_to_cover >= 5`) + positive catalyst + open->close > 0
       - `catalyst_early`: lower-threshold `1.0 ATR` + `2.0x` volume paired with a confirmed fresh SEC filing (1.01, 2.01, 2.02, Form 4 buy)
       - `edgar_offering`: SEC `424B5`/`424B4` prospectus supplement paired with a sharp drop (`<= -1.5 ATR`) for forced-flow snapback vs dilution triage
       - `edgar_insider_sale`: `$500k+` discretionary Form 4 open-market sales (+66bp 5d short in EDGAR study)
       - `unusual_options`: high `vol_oi_ratio >= 0.50` + `iv_rv_ratio >= 1.25` from `journal/paper/options/`
  2. Quant Pre-Ranker (replaces random SHA-256 tie-breaking within each priority tier):
       - Direction-aligned `open_to_close_ret` (+0.186 IC) & `first_30m_ret` (+0.092 IC)
       - Coiled volatility (`60d ATR pctl <= 25%`) + uncrowded 5d pre-run vs hedge
       - Proven SEC item hierarchy (`5.01`, `1.05`, `2.04`, `2.01`, `4.01`, `1.01`, cluster Form 4)
       - Small/mid-cap tilt (`$600M–$15B` market cap / `$20M–$300M/d` ADV where institutional digestion takes 3–7d)
  3. Dynamic Catalyst-First Sizing & Deadweight Removal:
       - Uncapped (up to 15) genuine Tier 1–2 disclosures & earnings (`edgar_*`, `earnings_gap_held`, `earnings_gap_faded`)
       - Deadweight demoted to 0 judged slots (`stretched`, `basket_stretched`, `factor_stretched`, `basket_big_move`, `basket_breakout`)
       - No dead-day padding: caps weak Tier-4 chart filler at `MAX_CHART_FILLER` (4) so quiet tapes stay lean (e.g. 6–12 names)
       - Hard pre-filter drops exhausted chases (`60d ATR pctl >= 90%` + `> 2.5 ATR` 5d run) & hard-to-borrow shorts (`>= 30%` fee)
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .. import edgar, journal, screen
from ..config import NY
from . import options, replay, side, triage

# v7 priority tiers (1 = highest conviction doors, 5 = unjudged deadweight control)
V7_TIERS: dict[str, int] = {
    "squeeze_catalyst": 1,
    "edgar_8k": 1,
    "edgar_8k_catalyst": 1,
    "edgar_13d": 1,
    "edgar_late_filing": 1,
    "edgar_insider_buy": 1,
    "edgar_insider_sale": 1,
    "edgar_offering": 1,
    "edgar_6k": 1,
    "catalyst_early": 1,
    "earnings_gap_held": 2,
    "earnings_gap_faded": 2,
    "earnings_report": 2,
    "unusual_options": 2,
    "live_move": 3,
    "overnight_move": 3,
    "relative_strength": 3,
    "relative_weakness": 3,
    "peer_readthrough": 3,
    "basket_breakdown": 3,
    "turn": 4,
    "breakout": 4,
    "breakdown": 4,
    "reclaim_200": 4,
    "lost_200": 4,
    "factor_turn": 4,
    # Proven deadweight demoted to 0 judged slots (kept in hits.csv only)
    "stretched": 5,
    "basket_stretched": 5,
    "factor_stretched": 5,
    "basket_big_move": 5,
    "basket_breakout": 5,
}

# Uncap genuine disclosures/earnings; strictly cap noisy chart filler
V7_CAPS: dict[str, int] = {
    "stretched": 0,
    "basket_stretched": 0,
    "factor_stretched": 0,
    "basket_big_move": 0,
    "basket_breakout": 0,
    "edgar_8k": 15,
    "edgar_8k_catalyst": 15,
    "edgar_insider_buy": 15,
    "edgar_insider_sale": 10,
    "edgar_offering": 10,
    "squeeze_catalyst": 15,
    "catalyst_early": 15,
    "earnings_gap_held": 15,
    "earnings_gap_faded": 12,
    "earnings_report": 10,
    "unusual_options": 8,
    "live_move": 10,
    "overnight_move": 10,
    "peer_readthrough": 3,
}
MAX_CHART_FILLER = 4  # Never pad a quiet day with >4 pure Tier-4 chart setups
MAX_TOTAL_V7 = 25

# Empirical SEC item boost weights (from 18,746-filing study)
EDGAR_ITEM_BOOST: dict[str, float] = {
    "5.01": 1.6,
    "1.05": 1.2,
    "2.04": 1.0,
    "2.01": 1.1,
    "4.01": 0.8,
    "1.01": 0.7,
    "1.02": 0.5,
}


def _load_market_caps() -> dict[str, float]:
    p = Path("data/market_caps.json")
    if not p.exists():
        return {}
    try:
        doc = json.loads(p.read_text())
        raw = doc.get("caps") if isinstance(doc, dict) and "caps" in doc else doc
        return {k: float(v) for k, v in (raw or {}).items() if isinstance(v, (int, float)) and v > 0}
    except (OSError, ValueError):
        return {}


def quant_priority_score(
    c: dict,
    session: str,
    *,
    micro_syms: dict[str, dict] | None = None,
    side_syms: dict[str, dict] | None = None,
    opt_syms: dict[str, dict] | None = None,
    caps: dict[str, float] | None = None,
) -> tuple[float, list[str]]:
    """Compute a strictly point-in-time quantitative priority score (higher = better) replacing random tie-breaks."""
    nm = c["name"]
    direction = c.get("direction") or "long"
    sgn = 1.0 if direction == "long" else -1.0
    score = 0.0
    reasons: list[str] = []

    # 1. Validated microstructure flow (open->close IC +0.186, first-30m IC +0.092)
    mf = (micro_syms or {}).get(nm) or {}
    if mf.get("open_to_close_ret") is not None:
        otc = float(mf["open_to_close_ret"]) * sgn
        pts = max(-1.5, min(1.5, otc * 30.0))
        score += pts
        if abs(pts) >= 0.4:
            reasons.append(f"open->close {otc * 100:+.1f}%")
    if mf.get("first_30m_ret") is not None:
        f30 = float(mf["first_30m_ret"]) * sgn
        pts = max(-1.0, min(1.0, f30 * 25.0))
        score += pts
        if abs(pts) >= 0.35:
            reasons.append(f"first-30m {f30 * 100:+.1f}%")
    if mf.get("last_hour_vol_share") is not None and float(mf["last_hour_vol_share"]) >= 0.25:
        score += 0.35
        reasons.append(f"final-hr vol {float(mf['last_hour_vol_share']) * 100:.0f}%")

    # 2. Coiled volatility & uncrowded 5d pre-run vs hedge
    if c.get("kind") in ("stock", "etf", None):
        rline = replay._format_regime_facts(nm, session)
        pline = replay._format_peer_facts(nm, c.get("hedge"), session)
        pctl, atr_pct = triage._parse_pctl_and_atr(rline)
        r5 = triage._parse_5d_prerun(pline)
        if pctl is not None:
            if pctl <= 25.0:
                score += 0.9
                reasons.append(f"coiled ATR pctl {pctl:.0f}%")
            elif pctl >= 85.0:
                score -= 0.7
                reasons.append(f"elevated ATR pctl {pctl:.0f}%")
        if r5 is not None and atr_pct and atr_pct > 0:
            run_atr = (r5 * sgn) / atr_pct
            if run_atr >= 2.0:
                score -= 0.8
                reasons.append(f"extended 5d run ({run_atr:+.1f} ATR)")
            elif -1.5 <= run_atr <= 0.75:
                score += 0.4

    # 3. Proven SEC item hierarchy & cluster Form 4
    for itm in c.get("items") or []:
        if itm in EDGAR_ITEM_BOOST:
            score += EDGAR_ITEM_BOOST[itm]
            reasons.append(f"SEC {itm}")
    if c.get("setup") == "edgar_insider_buy" and int(c.get("insiders") or 1) >= 2:
        score += 0.8
        reasons.append(f"{c['insiders']}-insider cluster")
    if c.get("setup") == "squeeze_catalyst":
        score += 1.2
        reasons.append("crowded-short squeeze")

    # 4. Small/mid-cap digestion sweet spot ($600M–$15B) vs hyper-efficient mega-cap (>$200B)
    mc = (caps or {}).get(nm)
    if mc is not None:
        if 6e8 <= mc <= 1.5e10:
            score += 0.55
            reasons.append(f"mid/small cap (${mc/1e9:.1f}B)")
        elif mc >= 2e11:
            score -= 0.35

    # 5. Options asleep (cheap IV vs RV) after a real catalyst -> bonus; options already screaming -> penalty
    of = ((opt_syms or {}).get(nm) or {}).get("facts") or {}
    if of.get("iv_rv_ratio") is not None:
        ratio = float(of["iv_rv_ratio"])
        if ratio <= 0.95:
            score += 0.45
            reasons.append(f"cheap IV ({ratio:.2f}x RV)")
        elif ratio >= 1.55 and c.get("setup") != "unusual_options":
            score -= 0.45

    # 6. Freshness bonus
    if c.get("fresh", True):
        score += 0.5

    return round(score, 3), reasons


def augment_v7_doors(
    candidates: list[dict],
    session: str,
    *,
    side_syms: dict[str, dict] | None = None,
    opt_syms: dict[str, dict] | None = None,
    micro_syms: dict[str, dict] | None = None,
    offerings: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Upgrade/layer v7 high-alpha doors (`squeeze_catalyst`, `edgar_offering`, `unusual_options`) onto raw candidates."""
    s_map = side_syms or {}
    o_map = opt_syms or {}
    m_map = micro_syms or {}
    off_map = offerings or {}

    out: list[dict] = []
    by_name: dict[str, dict] = {}
    for raw in candidates:
        c = dict(raw)
        nm = c["name"]
        # 1. Upgrade positive catalyst + crowded short interest -> `squeeze_catalyst`
        sf = ((s_map.get(nm) or {}).get("facts")) or {}
        si = sf.get("short_pct_float")
        dtc = sf.get("short_days_to_cover")
        otc = (m_map.get(nm) or {}).get("open_to_close_ret")
        is_pos_cat = c.get("direction") == "long" and c.get("setup") in (
            "earnings_gap_held", "edgar_8k_catalyst", "edgar_insider_buy", "live_move", "overnight_move", "catalyst_early"
        )
        crowded_short = (si is not None and float(si) >= 0.12) or (dtc is not None and float(dtc) >= 5.0)
        if is_pos_cat and crowded_short and (otc is None or float(otc) >= 0.0):
            orig = c["setup"]
            c["setup"] = "squeeze_catalyst"
            c["also"] = sorted({*(c.get("also") or []), orig})
            si_txt = f"SI {float(si)*100:.1f}% float" if si is not None else ""
            dtc_txt = f"{float(dtc):.1f}d to cover" if dtc is not None else ""
            tag = ", ".join(x for x in (si_txt, dtc_txt) if x)
            c["why"] = f"Squeeze catalyst ({tag}) on {orig}: {c.get('why') or ''}"

        # 2. Annotate forced-flow 424B5/424B4 offerings when present
        if nm in off_map:
            ev = off_map[nm][0]
            nums = c.get("numbers") or {}
            ret1 = nums.get("ret_1d")
            atrp = nums.get("atr_pct")
            if ret1 is not None and atrp and float(atrp) > 0 and (float(ret1) / float(atrp)) <= -1.5:
                orig = c["setup"]
                c["setup"] = "edgar_offering"
                c["direction"] = "long"
                c["also"] = sorted({*(c.get("also") or []), orig})
                c["why"] = f"{ev['why']} with sharp {float(ret1)*100:+.1f}% drop ({float(ret1)/float(atrp):.1f} ATR) — evaluate sponsor exit snapback vs dilution"

        # 3. Annotate unusual options dislocation
        of = ((o_map.get(nm) or {}).get("facts")) or {}
        vo = of.get("vol_oi_ratio")
        ivr = of.get("iv_rv_ratio")
        tot_v = int(of.get("total_opt_vol") or 0)
        if vo is not None and float(vo) >= 0.50 and tot_v >= 2000 and (ivr is None or float(ivr) >= 1.25):
            c["also"] = sorted({*(c.get("also") or []), "unusual_options"})
            if V7_TIERS.get(c.get("setup", ""), 4) >= 4:
                c["setup"] = "unusual_options"
                c["why"] = f"Unusual options activity ({tot_v:,} vol, {float(vo):.2f}x OI): {c.get('why') or ''}"

        by_name[nm] = c
        out.append(c)
    return out


def rerank_v7(
    screen_payload: dict,
    *,
    max_total: int = MAX_TOTAL_V7,
    max_chart_filler: int = MAX_CHART_FILLER,
    fetch_offerings: bool = False,
) -> dict[str, Any]:
    """Transform a raw `screen.py` payload into a v7 catalyst-first, quant-ranked, deadweight-free shortlist.

    Can operate on any live or nightly screen payload (non-destructively returns a new dict).
    """
    session = str(screen_payload.get("session") or screen_payload.get("next_session") or screen_payload.get("as_of"))
    slot = str(screen_payload.get("slot") or "night")
    as_of = date.fromisoformat(str(screen_payload.get("as_of") or session))
    sd = date.fromisoformat(session)

    side_syms = ((side.load(sd) or {}).get("symbols")) or {}
    opt_syms = ((options.load(sd) or {}).get("symbols")) or {}
    caps = _load_market_caps()

    micro_syms: dict[str, dict] = {}
    for base_dir in (Path("data/features"), journal.JOURNAL / "features"):
        mp = base_dir / f"{session}-{slot}.json"
        if mp.exists():
            try:
                micro_syms = (json.loads(mp.read_text()) or {}).get("features") or {}
                break
            except (OSError, ValueError):
                pass

    raw_cands = list(screen_payload.get("candidates") or [])
    offerings = {}
    if fetch_offerings and raw_cands:
        stock_syms = [c["name"] for c in raw_cands if c.get("kind") == "stock"]
        offerings = edgar.fetch_offerings(stock_syms, as_of)

    augmented = augment_v7_doors(
        raw_cands, session,
        side_syms=side_syms, opt_syms=opt_syms, micro_syms=micro_syms, offerings=offerings,
    )
    survivors, pre_dropped = triage.deterministic_prefilter(augmented, session, side_syms=side_syms)

    scored: list[dict] = []
    deadweight_dropped: list[dict] = []
    for c in survivors:
        tier = V7_TIERS.get(c.get("setup") or "", 4)
        cap = V7_CAPS.get(c.get("setup") or "", 6)
        if tier >= 5 or cap == 0:
            deadweight_dropped.append({"candidate": c["name"], "setup": c.get("setup"), "reason": "v7 deadweight tier 5"})
            continue
        qscore, qreasons = quant_priority_score(
            c, session, micro_syms=micro_syms, side_syms=side_syms, opt_syms=opt_syms, caps=caps
        )
        c["v7_tier"] = tier
        c["v7_quant_score"] = qscore
        c["v7_quant_reasons"] = qreasons
        scored.append(c)

    # Sort strictly by (v7_tier ascending, quant_priority_score descending) — NO random SHA-256 tie-break!
    scored.sort(key=lambda c: (c["v7_tier"], -c["v7_quant_score"], c["name"]))

    chosen: list[dict] = []
    overflow: list[dict] = []
    per_setup: dict[str, int] = {}
    chart_filler_n = 0

    for c in scored:
        st = c.get("setup") or ""
        tier = c["v7_tier"]
        cap = V7_CAPS.get(st, 6)
        if len(chosen) >= max_total:
            overflow.append(c)
            continue
        if per_setup.get(st, 0) >= cap:
            overflow.append(c)
            continue
        # Dynamic sizing: never pad a quiet tape with > max_chart_filler pure Tier-4 chart setups
        if tier >= 4:
            if chart_filler_n >= max_chart_filler:
                overflow.append(c)
                continue
            chart_filler_n += 1
        per_setup[st] = per_setup.get(st, 0) + 1
        c["v7_rank"] = len(chosen) + 1
        chosen.append(c)

    return {
        **screen_payload,
        "version": "v7_preview",
        "candidates": chosen,
        "v7_meta": {
            "built_at": datetime.now(NY).isoformat(timespec="seconds"),
            "input_candidates": len(raw_cands),
            "selected": len(chosen),
            "chart_filler_used": chart_filler_n,
            "prefilter_dropped": pre_dropped,
            "deadweight_dropped": deadweight_dropped,
            "overflow_count": len(overflow),
        },
    }
