"""v8 Screener — Two-Channel State-Change Detection + Stage-0 Headline Bouncer + Submodular ERV Selection.

Replaces the legacy 25-setup boolean zoo, rigid priority tiers, SHA-256 tie-breaks, peer_readthrough,
and basket folding with a clean, judge-coupled attention allocator:

  Part 1 — Hit List (operating stocks only; close >= $5, ADV >= $15M, ATR >= 1.0%, no 8-K 3.01 delistings):
    - Channel A1 (Earnings): any recent earnings release (Yahoo or SEC 8-K 2.02, no move bar).
    - Channel A2 (Rare Filings): initial 13D, NT 10-K/10-Q, discretionary Form 4 buys, and rare structural
      8-K items (1.03, 1.05, 2.01, 2.04, 4.01, 4.02, 5.01).
    - Channel B (Unified Tape Surprise Energy): one smooth ellipse over beta-adjusted residual move vs
      best-fit sector/industry ETF (z_ret) and abnormal volume (z_vol):
          E_tape = sqrt(z_ret^2 + (1.4 * z_vol)^2) >= 2.0
      with a pinned-range guard (z_ret >= 1.0, or vol >= 2.2x with true range >= 1.0 ATR / |ret| >= 1.5%).
      Routine 8-Ks (1.01, 1.02, 2.05, 2.06, 5.02, 7.01, 8.01) and Form 6-Ks attach as catalyst tags when
      the stock clears Channel B rather than receiving unconditional Tier-1 priority.

  Part 2 — Candidate List (up to 25 slots, dynamically sized):
    - Step 2A (Stage-0 Headline Bouncer, live passes): single cheap zero-tool LLM call (~$0.04, ~7s)
      reading free disk SEC filing excerpts + 1-line tape summary to score Catalyst Materiality M in {0..3}.
      M=0 kills closed cash buyouts, delistings, routine debt refis, ex-div drops, and admin 6-Ks.
      Code-enforced guardrail: unexplained tape shocks (no filing, E_tape >= 2.0) are NEVER killed.
    - Step 2B (Unified Expected Research Value):
          ERV = 1.0*M + 0.65*min(E_tape, 5.0) + cap_adj + atr_adj + hedge_adj + fresh_adj
    - Step 2C (Greedy Submodular Diversity + Dynamic Early Stopping):
      picks candidates one by one maximizing ERV minus penalties for repeated (hedge, direction),
      canonical GICS sector, and shared theme basket; stops when marginal ERV drops below 2.0.
      Live presentation order is shuffled with hidden `screen_rank` preserved for scoring.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import random
import time
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from . import caps as caps_mod
from . import earnings, edgar, journal, meridian, screen, universe
from .config import NY
from .market import basket_library
from .universe import BARS_ONLY, ETFS

log = logging.getLogger(__name__)

# --- Part 1: Hit List thresholds ---
MIN_PRICE = 5.0
MIN_DOLLAR_VOLUME = screen.MIN_DOLLAR_VOLUME   # $15M median 20d ADV
MIN_ATR_PCT = 0.01                             # 1.0% daily ATR floor kills pinned cash buyouts (e.g. AES at 0.24%)
TAPE_ENERGY_MIN = 2.0                          # E_tape = sqrt(z_ret^2 + (1.4 * z_vol)^2) >= 2.0
VOL_SURGE_MIN = 2.2                            # pure volume surge threshold when |z_ret| < 1.0
VOL_SURGE_RANGE_ATR = 1.0                      # intraday true range / ATR60 guard against pinned-price buyout prints
VOL_SURGE_MIN_ABS_RET = 0.015                  # fallback |ret_1d| guard when partial/intraday range is unavailable
EARLY_MORNING_MINUTES = 45                     # cap noisy projected volume early in regular session
EARLY_MORNING_VR_CAP = 3.0
RARE_8K_ITEMS = frozenset({"1.03", "1.05", "2.01", "2.04", "3.02", "4.01", "4.02", "5.01"})
DELISTING_8K_ITEM = "3.01"

# --- Part 2: Candidate selection & bouncer parameters ---
TOP = screen.TOP                               # 25 candidate ceiling per pass
MORE = screen.MORE                             # 15 overflow items shown in `more`
MIN_MARGINAL_ERV = 2.0                         # dynamic early-stopping floor for quiet tapes
HEDGE_DIR_PENALTY = 0.45                       # penalty per already-picked (hedge_etf, direction)
SECTOR_PENALTY = 0.35                          # penalty per already-picked canonical GICS sector
BASKET_PENALTY = 0.30                          # penalty per shared theme basket (capped at 2)
BOUNCER_MODEL = "claude-sonnet-5-5"
BOUNCER_EFFORT = "low"
BOUNCER_MAX_HITS = 60                          # max top hits sent to Stage-0 bouncer
BOUNCER_MAX_SEC_FETCH = 16                     # max live SEC excerpt reads for bouncer
BOUNCER_TIMEOUT = 90

# Canonical 11-sector normalization across S&P GICS and Nasdaq/smallmid labels.
_SECTOR_MAP: dict[str, str] = {
    "information technology": "Technology",
    "technology": "Technology",
    "tech": "Technology",
    "health care": "Health Care",
    "healthcare": "Health Care",
    "financials": "Financials",
    "finance": "Financials",
    "financial services": "Financials",
    "consumer discretionary": "Consumer Discretionary",
    "consumer cyclical": "Consumer Discretionary",
    "consumer staples": "Consumer Staples",
    "consumer defensive": "Consumer Staples",
    "communication services": "Communication Services",
    "telecommunications": "Communication Services",
    "industrials": "Industrials",
    "energy": "Energy",
    "materials": "Materials",
    "basic materials": "Materials",
    "utilities": "Utilities",
    "real estate": "Real Estate",
}

_HEDGE_SECTOR_FALLBACK: dict[str, str] = {
    "XLK": "Technology", "SMH": "Technology", "SOXX": "Technology", "XSD": "Technology",
    "IGV": "Technology", "CIBR": "Technology",
    "XLV": "Health Care", "XBI": "Health Care", "IBB": "Health Care", "IHI": "Health Care",
    "XLF": "Financials", "KRE": "Financials", "KBE": "Financials", "KIE": "Financials",
    "XLY": "Consumer Discretionary", "XRT": "Consumer Discretionary", "XHB": "Consumer Discretionary", "ITB": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLC": "Communication Services",
    "XLI": "Industrials", "IYT": "Industrials", "JETS": "Industrials", "PAVE": "Industrials", "XAR": "Industrials",
    "XLE": "Energy", "XOP": "Energy", "OIH": "Energy", "URA": "Energy", "TAN": "Energy",
    "XLB": "Materials", "XME": "Materials", "COPX": "Materials", "GDX": "Materials",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
}

_BOUNCER_PROMPT = """You are the Stage-0 Headline Bouncer for an equity swing-trading screen (1-10 session horizon).
You have ZERO tools. Your ONLY job is to score each hit's Catalyst Materiality `m` from 0 to 3:

  0 = GARBAGE / KILL (narrow, factual only):
      ONLY score 0 for closed or pending cash buyouts/mergers, share cancellations/delistings,
      routine debt or credit-facility amendments/refinancings, routine director retirements/hires,
      ex-dividend price drops, or routine administrative foreign 6-K/boilerplate filings with no real catalyst.
      NEVER score 0 just because you think a real move might already be priced in.
      NEVER score an unexplained tape shock (no filing excerpt, E >= 2.0) as 0!
  1 = UNEXPLAINED TAPE DISLOCATION:
      Real abnormal price/volume move with no filing attached yet (web research must discover why).
  2 = STANDARD CATALYST:
      Earnings release with modest reaction, single insider open-market buy, or moderate substantive corporate update.
  3 = HIGH-MATERIALITY CATALYST:
      Major earnings/guidance surprise, M&A/contract/clinical readout, distress/default/cyber/control 8-K,
      insider cluster or large C-suite buy, initial activist 13D, or massive tape shock (E >= 3.5).

Rules:
- Never predict trade direction or replace the deep judge.
- Cover EVERY listed symbol exactly once.
- Return ONLY valid JSON (no markdown fences):
  {"scores": [{"name": "SYM", "m": 2, "why": "<=12 words"}]}
""".strip()


def canonical_sector(symbol: str, hedge: str | None = None) -> str:
    """Normalize a stock's sector into one of the 11 canonical GICS sectors (falling back to hedge ETF)."""
    from . import smallcap

    info = universe.INDEX_STOCK_INFO.get(symbol) or smallcap.stocks().get(symbol) or {}
    raw = str(info.get("sector") or "").strip().lower()
    if raw in _SECTOR_MAP:
        return _SECTOR_MAP[raw]
    if hedge and hedge in _HEDGE_SECTOR_FALLBACK:
        return _HEDGE_SECTOR_FALLBACK[hedge]
    return hedge or "Other"


def _tape_metrics(f: dict, hedge: str, hedge_fit: dict | None, hedge_ret1: float | None,
                  slot: str | None = None) -> dict[str, float]:
    """Compute factor-neutralized residual return (z_ret), abnormal volume (z_vol), and Tape Surprise Energy."""
    atrp = f.get("atr_pct_60d") or f.get("atr_pct") or 0.0
    if not atrp or atrp <= 0.005:
        return {"z_ret": 0.0, "z_vol": 0.0, "tape_energy": 0.0, "resid_ret": 0.0, "tr_atr": 0.0, "eff_vr": 1.0}

    ret1 = float(f["ret_1d"])
    beta = float((hedge_fit or {}).get("beta_60d") if (hedge_fit or {}).get("beta_60d") is not None else (f.get("beta_spy") or 1.0))
    beta = max(0.0, min(3.0, beta))
    if hedge_ret1 is not None and np.isfinite(hedge_ret1):
        resid_ret = ret1 - beta * float(hedge_ret1)
    elif f.get("ret_1d_beta_adj") is not None:
        resid_ret = float(f["ret_1d_beta_adj"])
    else:
        resid_ret = ret1
    z_ret_reg = abs(resid_ret) / atrp

    # Overnight / extended-hours move (when active on night or pre-market morning passes)
    ext_z = 0.0
    ext_signed = resid_ret
    o = f.get("overnight")
    if o and o.get("trading"):
        o_z = abs(float(o["rel_atr"]))
        if o.get("gap_z") is not None:
            o_z = max(o_z, abs(float(o["gap_z"])) * 0.65)
        if o_z > ext_z:
            ext_z = o_z
            ext_signed = float(o.get("beta_adj") if o.get("beta_adj") is not None else o["move"])
    x = f.get("live")
    if x and x.get("phase") != "regular" and int(x.get("bars") or 0) >= 5 and x.get("move_atr") is not None:
        lx_z = abs(float(x["move_atr"]))
        if lx_z > ext_z:
            ext_z = lx_z
            ext_signed = float(x["move"])

    eff_z_ret = min(max(z_ret_reg, ext_z), 12.0)

    # Volume ratio: cap noisy full-day projection in the first 45 minutes of regular trading
    vr = float(f.get("vol_ratio") or 1.0)
    partial = f.get("partial")
    if partial and int(partial.get("minutes") or 0) < EARLY_MORNING_MINUTES:
        vr = min(vr, EARLY_MORNING_VR_CAP)
    z_vol = math.log2(vr) if vr > 1.0 else 0.0

    # Today's true range / ATR60 (guards against pinned cash buyouts printing high volume at a flat price)
    c, h, lo = f["c"], f["h"], f["l"]
    prev_c = float(c[-2]) if len(c) >= 2 and c[-2] > 0 else float(c[-1])
    tr_today = max(float(h[-1] - lo[-1]), abs(float(h[-1]) - prev_c), abs(float(lo[-1]) - prev_c)) / prev_c
    tr_atr = tr_today / atrp if atrp > 0 else 0.0

    tape_e = math.sqrt(eff_z_ret ** 2 + (1.4 * z_vol) ** 2)
    signed_move = ext_signed if ext_z > z_ret_reg else resid_ret
    return {
        "z_ret": round(eff_z_ret, 3),
        "z_vol": round(z_vol, 3),
        "tape_energy": round(tape_e, 3),
        "resid_ret": round(resid_ret, 5),
        "signed_move": round(signed_move, 5),
        "tr_atr": round(tr_atr, 2),
        "eff_vr": round(vr, 2),
        "ext_z": round(ext_z, 3),
        "z_ret_reg": round(z_ret_reg, 3),
    }


def _symbol_candidate(sym: str, f: dict, hedge: str, hedge_fit: dict | None, hedge_ret: pd.Series,
                      hedge_ret1: float | None, reports: dict, days: screen._Days,
                      edgar_hits: list[dict] | None, groups: dict[str, list[dict]],
                      slot: str | None = None, *, min_dollar_volume: float | None = None,
                      min_atr_pct: float | None = None, smallcap_info: dict | None = None,
                      corp_action: dict | None = None) -> dict | None:
    """Part 1: Two-channel state-change detector for one operating stock, or None."""
    # Operating-stock & pinned-buyout hygiene
    if sym in ETFS or sym in BARS_ONLY:
        return None
    # Deterministic Sharadar corporate-action kill guard (cash buyouts, delistings, liquidations)
    if corp_action and corp_action.get("kill"):
        return None
    dv_floor = MIN_DOLLAR_VOLUME if min_dollar_volume is None else min_dollar_volume
    atr_floor = MIN_ATR_PCT if min_atr_pct is None else min_atr_pct
    if float(f["close"]) < MIN_PRICE or float(f["usd_volume"]) < dv_floor:
        return None
    atr14 = float(f.get("atr_pct") or 0.0)
    atr60 = float(f.get("atr_pct_60d") or atr14)
    if atr14 < atr_floor or atr60 < atr_floor:
        return None

    edgar_hits = edgar_hits or []
    # Explicit delisting / completed-buyout 8-K 3.01 guard
    if any(DELISTING_8K_ITEM in (ev.get("items") or []) for ev in edgar_hits):
        return None

    tm = _tape_metrics(f, hedge, hedge_fit, hedge_ret1, slot=slot)
    tape_e = tm["tape_energy"]
    z_ret = tm["z_ret"]
    vr = tm["eff_vr"]
    tr_atr = tm["tr_atr"]
    ret1 = float(f["ret_1d"])
    atrp = f.get("atr_pct_prev") or atr14

    earn_links = [ev["url"] for ev in edgar_hits if ev.get("setup") == "edgar_earnings" and ev.get("url")]

    # --- Channel A1: Earnings (reaction within last 2 sessions, or 8-K 2.02 — NO move bar) ---
    earn_hit = None
    for r in reports.get(sym, []):
        k_day = days.reaction(r)
        if k_day is None or k_day not in set(f["dates"][-3:]):
            continue
        k = int(np.where(f["dates"] == k_day)[0][0])
        c, o, h, lo, v, a = f["c"], f["o"], f["h"], f["l"], f["v"], f["a"]
        gap = o[k] / c[k - 1] - 1
        gap_atr = gap / (a[k - 1] / c[k - 1]) if a[k - 1] else 0.0
        rng = h[k] - lo[k]
        pos = (c[k] - lo[k]) / rng if rng > 0 else 0.5
        volr = v[k] / v[max(0, k - 20):k].mean() if v[max(0, k - 20):k].mean() > 0 else 1.0
        day_ret = c[k] / c[k - 1] - 1
        rel = day_ret - float(hedge_ret.get(pd.Timestamp(k_day), 0.0))
        ago = len(c) - 1 - k
        when = {0: "today", 1: "yesterday"}.get(ago, f"{ago} sessions ago")
        head = (f"reported {r['date']} {r['session'].replace('_', ' ')}, reacted {when}: gap {screen._pct(gap)} "
                f"({gap_atr:+.1f} ATR), day {screen._pct(day_ret)}, {screen._pct(rel)} against {hedge}, volume {volr:.1f}x")
        if r.get("surprise_pct") is not None:
            head += f", EPS surprise {r['surprise_pct']:+.0f}%"
        if abs(gap_atr) >= 1.5:
            d = 1 if gap > 0 else -1
            strong = pos >= 2 / 3 if d > 0 else pos <= 1 / 3
            weak = pos <= 1 / 3 if d > 0 else pos >= 2 / 3
            mid = lo[k] + rng / 2
            held = d * (c[-1] - mid) > 0
            if strong and volr >= 2 and held:
                earn_hit = ("earnings_gap_held", d, abs(gap_atr), f"{head}; held in the {'top' if d > 0 else 'bottom'} third")
                break
            if weak:
                earn_hit = ("earnings_gap_faded", -d, abs(gap_atr), f"{head}; faded against the gap")
                break
        if ago <= 1:
            move_sign = rel if rel else day_ret
            d = -1 if move_sign < 0 else 1
            earn_hit = ("earnings_report", d, max(0.5, z_ret), head)
            break

    if earn_hit is None and earn_links:
        ev = next(e for e in edgar_hits if e.get("setup") == "edgar_earnings")
        ext_live = f.get("live") if (f.get("live") and f["live"]["phase"] != "regular") else None
        if ext_live and abs(ext_live["move"]) >= 0.005:
            move_sign = ext_live["move"]
            phase_lbl = "after-hours" if ext_live["phase"] == "post" else "pre-market"
            mv_txt = f"{screen._pct(ext_live['move'])} {phase_lbl} ({ext_live['move_atr']:+.1f} ATR)"
        else:
            move_sign = ret1
            mv_txt = f"{screen._pct(ret1)} today ({ret1 / atrp:+.1f} ATR)" if atrp else screen._pct(ret1)
        d = -1 if move_sign < 0 else 1
        earn_hit = ("earnings_report", d, max(0.5, z_ret), f"{ev['why']}; {mv_txt}")

    # --- Channel A2: Rare high-signal SEC filings (unconditional) ---
    rare_evs = [
        ev for ev in edgar_hits
        if ev.get("setup") in ("edgar_13d", "edgar_late_filing", "edgar_insider_buy")
        or (ev.get("setup") in ("edgar_8k", "edgar_8k_catalyst")
            and any(it in RARE_8K_ITEMS for it in (ev.get("items") or [])))
    ]
    # Routine 8-Ks & 6-Ks attach as tags ONLY when Channel B fires
    other_evs = [
        ev for ev in edgar_hits
        if ev not in rare_evs and ev.get("setup") not in ("edgar_earnings", "edgar_insider_sale")
    ]

    # --- Channel B: Unified Tape Surprise Energy ---
    is_tape = (tape_e >= TAPE_ENERGY_MIN) and (
        z_ret >= 1.0 or (vr >= VOL_SURGE_MIN and (tr_atr >= VOL_SURGE_RANGE_ATR or abs(ret1) >= VOL_SURGE_MIN_ABS_RET))
    )

    if not (earn_hit or rare_evs or is_tape):
        return None

    # Build the unified candidate record
    also: list[str] = []
    filed = None
    if earn_hit is not None:
        setup, d_sign, strength, why = earn_hit
        channel = "A1:earnings"
        m_prior = 3 if (z_ret >= 2.0 or vr >= 3.0) else 2
        if is_tape:
            also.append(f"tape_shock (E={tape_e:.1f})")
    elif rare_evs:
        ev = rare_evs[0]
        setup = ev["setup"]
        if setup == "edgar_8k_catalyst":
            setup = "edgar_8k"
        channel = f"A2:{setup}"
        m_prior = 3 if (setup in ("edgar_13d", "edgar_late_filing") or int(ev.get("insiders") or 1) >= 2
                        or float(ev.get("value") or 0) >= 500_000) else 2
        if setup == "edgar_insider_buy":
            d_sign = 1
            strength = min(6.0, float(ev.get("value") or edgar.FORM4_SINGLE_MIN) / edgar.FORM4_SINGLE_MIN)
        elif setup in ("edgar_13d", "edgar_late_filing"):
            d_sign = 1 if setup == "edgar_13d" else -1
            strength = max(2.0, z_ret)
        else:
            d_sign = 1 if (ev.get("direction") == "long" or (tm["signed_move"] > 0 and z_ret >= 1.0)) else -1
            strength = max(2.0, z_ret)
        why = ev["why"]
        filed = ev.get("filed")
        if is_tape:
            why += f"; {screen._pct(ret1)} ({tm['resid_ret'] / atr60:+.1f} ATR vs {hedge}, {vr:.1f}x vol)"
            also.append(f"tape_shock (E={tape_e:.1f})")
    else:
        o = f.get("overnight")
        x = f.get("live")
        d_sign = 1 if tm["signed_move"] >= 0 else -1
        strength = tape_e
        if o and o.get("trading") and tm["ext_z"] > tm["z_ret_reg"] and abs(o["rel_atr"]) >= screen.OVERNIGHT_MOVE_ATR:
            setup = "overnight_move"
            why = screen._overnight_text(o)
        elif x and x.get("phase") != "regular" and tm["ext_z"] > tm["z_ret_reg"] and abs(x["move_atr"]) >= 1.5:
            setup = "live_move"
            why = screen._live_text(x) + (f"; {x['reported']}" if x.get("reported") else "")
        else:
            setup = "tape_shock"
            proj = ", projected to a full day" if f.get("partial") else ""
            why = (f"{screen._pct(ret1)} ({tm['resid_ret'] / atr60:+.1f} ATR vs {hedge}) on {vr:.1f}x volume{proj}, "
                   f"range {tr_atr:.1f} ATR (tape energy {tape_e:.1f})")
        if other_evs:
            channel = "B:tape+filing"
            m_prior = 2
            filed = other_evs[0].get("filed")
            why = f"{other_evs[0]['why']}; {why}"
            also.append(other_evs[0]["setup"])
        else:
            channel = "B:tape_shock"
            m_prior = 1

    all_links = list(dict.fromkeys([
        *(u for ev in edgar_hits for u in (ev.get("urls") or ([ev["url"]] if ev.get("url") else []))),
        *earn_links,
    ]))

    verdict, nums = screen._verdict(f)
    if text := screen._fit_text(hedge, hedge_fit):
        verdict += f"; {text}"
    nums.update({
        "tape_energy": tape_e,
        "resid_atr_60d": round(tm["resid_ret"] / atr60, 3),
        "tr_atr_60d": tr_atr,
    })
    nxt = screen._next_report(sym, reports, days)
    direction = "long" if d_sign > 0 else "short"
    door, route = screen.route_of(setup, "stock")
    sec = canonical_sector(sym, hedge)

    cand = {
        "name": sym,
        "kind": "stock",
        "setup": setup,
        "direction": direction,
        "strength": round(float(abs(strength)), 2),
        "why": why,
        "adjust": {},
        "hedge": hedge,
        "hedge_fit": hedge_fit,
        "baskets": [b["name"] for b in groups.get(sym, [])],
        "sector": sec,
        "channel": channel,
        "tape_energy": round(tape_e, 2),
        "z_ret": round(z_ret, 2),
        "m_prior": m_prior,
        "bouncer_m": m_prior,
        "bouncer_why": "",
        "chart": verdict,
        "numbers": nums,
        "next_earnings": {k: v for k, v in nxt.items() if k != "reacts"} if nxt else None,
        "also": also,
        "door": door,
        "route": route,
        "screen_tier": 1 if channel.startswith("A") else 2,
    }
    if all_links:
        cand["primary_links"] = all_links
    if smallcap_info is not None:
        cand["biotech"] = bool(smallcap_info.get("biotech"))
        # Small-cap own-data base-rate warning: heavy-volume no-filing up spikes fade ~40-50 bp next session
        if channel == "B:tape_shock" and not all_links and direction == "long" and vr >= 2.0:
            warn = "heavy-volume no-filing spike fades ~40-50 bp next session (confirm real news before going long)"
            cand["smallcap_warning"] = warn
            cand["why"] = f"{cand['why']}; small-cap base rate: {warn}"
    if filed:
        cand["filed"] = filed
    if corp_action and corp_action.get("events"):
        ev0 = corp_action["events"][-1]
        note = f"corporate action: {ev0['action']} ({ev0['date']})"
        cand["corp_action_note"] = note
        cand["also"].append(f"corp_action:{ev0['action']}")
    return cand


def _fetch_sec_excerpts(cands: list[dict], max_fetch: int = BOUNCER_MAX_SEC_FETCH) -> dict[str, str]:
    """Fetch brief ~450-char SEC filing excerpts in parallel for filing-backed hits (never raises)."""
    targets = [(c["name"], c["primary_links"][0]) for c in cands if c.get("primary_links")][:max_fetch]
    if not targets:
        return {}
    out: dict[str, str] = {}

    def _one(sym: str, url: str) -> tuple[str, str]:
        try:
            txt = edgar.read_url(url, max_chars=450)
            return sym, " ".join(txt.split())[:420]
        except Exception:  # noqa: BLE001
            return sym, ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for sym, txt in ex.map(lambda p: _one(p[0], p[1]), targets):
            if txt:
                out[sym] = txt
    return out


def bounce_hits(cands: list[dict], session: str, slot: str, *, caps: dict[str, float] | None = None,
                runner=None, excerpt_fetcher=None) -> tuple[list[dict], list[dict], dict[str, Any]]:
    """Step 2A: Cheap zero-tool Stage-0 Headline Bouncer (~$0.04, ~7s).

    Scores Catalyst Materiality `bouncer_m` in {0..3}.
    Code-enforced safety invariant: a pure unexplained tape shock (no SEC filing, tape_energy >= 2.0)
    is NEVER killed (`m = 0` is clamped to `1`). Fails open to deterministic `m_prior` on any error.
    """
    if not cands:
        return [], [], {"ran": False, "reason": "no_hits"}

    # Pre-sort so if > BOUNCER_MAX_HITS arrive on peak earnings days, the top hits are bounced
    ranked = sorted(cands, key=lambda c: -(c["m_prior"] + 0.65 * min(c["tape_energy"], 5.0)))
    to_bounce = ranked[:BOUNCER_MAX_HITS]
    unbounced = ranked[BOUNCER_MAX_HITS:]

    excerpts = (excerpt_fetcher or _fetch_sec_excerpts)(to_bounce)
    cap_map = caps or {}
    lines = []
    for i, c in enumerate(to_bounce, 1):
        nm = c["name"]
        nums = c.get("numbers") or {}
        mc = cap_map.get(nm)
        cap_s = f"${mc / 1e9:.1f}B" if mc else "?"
        r1 = float(nums.get("ret_1d") or 0.0) * 100.0
        vr = float(nums.get("vol_ratio") or 1.0)
        line = (f"{i}. {nm} | {c['channel']} | {r1:+.1f}% (z={c['z_ret']:.1f}, vol={vr:.1f}x, E={c['tape_energy']:.1f}) "
                f"| cap={cap_s} | {c['why'][:140]}")
        if ex := excerpts.get(nm):
            line += f"\n   SEC excerpt: {ex}"
        lines.append(line)

    prompt = f"{_BOUNCER_PROMPT}\n\n# Hits for {session} {slot} ({len(to_bounce)} hits)\n\n" + "\n".join(lines)
    t0 = time.monotonic()
    try:
        from .paper import jury, replay
        call = runner or jury._shadow_claude_runner
        resp = call(prompt, model=BOUNCER_MODEL, effort=BOUNCER_EFFORT, timeout=BOUNCER_TIMEOUT)
        parsed = replay._extract_json(resp.get("text") or "")
        items = parsed.get("scores")
        if not isinstance(items, list):
            raise ValueError("bouncer reply missing 'scores' list")
        by_nm = {str(x["name"]): x for x in items if isinstance(x, dict) and x.get("name")}
    except Exception as e:  # noqa: BLE001 - never break a live screen if bouncer fails
        log.warning("screen_v8_bouncer_failed session=%s slot=%s error=%r", session, slot, e)
        return list(cands), [], {"ran": False, "error": f"{type(e).__name__}: {e}"[:180], "seconds": round(time.monotonic() - t0, 1)}

    kept: list[dict] = []
    killed: list[dict] = []
    for c in to_bounce:
        item = by_nm.get(c["name"])
        if item is not None:
            raw_m = int(max(0, min(3, int(item.get("m", c["m_prior"])))))
            why = str(item.get("why") or "")[:140]
            # Safety guardrail: NEVER kill an unexplained tape shock (no filing attached, E >= 2.0)
            is_unexplained_tape = (not c.get("primary_links")) and c["channel"] == "B:tape_shock" and c["tape_energy"] >= TAPE_ENERGY_MIN
            if raw_m == 0 and is_unexplained_tape:
                raw_m = 1
                why = f"[guarded] {why}"[:140]
            c["bouncer_m"] = raw_m
            c["bouncer_why"] = why
        if c["bouncer_m"] <= 0:
            killed.append(c)
        else:
            kept.append(c)
    kept.extend(unbounced)
    meta = {
        "ran": True,
        "model": BOUNCER_MODEL,
        "effort": BOUNCER_EFFORT,
        "evaluated": len(to_bounce),
        "sec_excerpts": len(excerpts),
        "killed": len(killed),
        "killed_names": [c["name"] for c in killed],
        "cost_usd": round(float(resp.get("cost_usd") or 0.0), 4),
        "seconds": round(time.monotonic() - t0, 1),
    }
    return kept, killed, meta


def compute_erv(c: dict, market_cap: float | None, *, channel_a_boost: float = 0.0) -> float:
    """Step 2B: Unified Expected Research Value (ERV) replacing hard tiers & SHA-256 tie-breaks."""
    m = float(c.get("bouncer_m", c.get("m_prior", 1)))
    te = min(float(c.get("tape_energy") or 0.0), 5.0)

    # Small/mid digestion sweet spot ($600M-$15B) vs hyper-efficient mega-caps ($150B+)
    cap_adj = 0.0
    if market_cap and market_cap > 0:
        mc_b = market_cap / 1e9
        if mc_b < 15.0:
            cap_adj = 0.70
        elif mc_b < 50.0:
            cap_adj = 0.25
        elif mc_b >= 150.0:
            cap_adj = -0.90

    # Cost-clearance / idiosyncratic room (ATR%)
    nums = c.get("numbers") or {}
    atr_pct = float(nums.get("atr_pct_60d") or nums.get("atr_pct") or 0.03) * 100.0
    atr_adj = -0.80 if atr_pct < 1.8 else (0.30 if atr_pct >= 3.0 else 0.0)

    # Clean sector/industry hedge isolation & freshness
    h_corr = (c.get("hedge_fit") or {}).get("corr_60d")
    hedge_adj = 0.25 if (h_corr is not None and float(h_corr) >= 0.55) else 0.0
    fresh_adj = 0.35 if c.get("fresh", True) else -0.35
    disc_adj = channel_a_boost if str(c.get("channel") or "").startswith("A") else 0.0

    return round(1.0 * m + 0.65 * te + cap_adj + atr_adj + hedge_adj + fresh_adj + disc_adj, 3)


def select_candidates(cands: list[dict], *, max_k: int = TOP, floor: float = MIN_MARGINAL_ERV) -> tuple[list[dict], list[dict]]:
    """Step 2C: Greedy submodular sector-diverse selection with dynamic early stopping."""
    rem = list(cands)
    chosen: list[dict] = []
    hd_cnt: dict[tuple[str, str], int] = {}
    sec_cnt: dict[str, int] = {}
    b_cnt: dict[str, int] = {}

    while rem and len(chosen) < max_k:
        best: dict | None = None
        best_mv = -1e9
        for c in rem:
            hd = (c.get("hedge") or "SPY", c.get("direction") or "long")
            sec = c.get("sector") or hd[0]
            b_pen = sum(b_cnt.get(b, 0) for b in (c.get("baskets") or []))
            mv = (float(c["erv_score"])
                  - HEDGE_DIR_PENALTY * hd_cnt.get(hd, 0)
                  - SECTOR_PENALTY * sec_cnt.get(sec, 0)
                  - BASKET_PENALTY * min(b_pen, 2))
            if mv > best_mv or (mv == best_mv and best is not None and c["name"] < best["name"]):
                best_mv, best = mv, c
        if best is None or best_mv < floor:
            break
        best["marg_erv"] = round(best_mv, 3)
        chosen.append(best)
        rem.remove(best)
        hd = (best.get("hedge") or "SPY", best.get("direction") or "long")
        sec = best.get("sector") or hd[0]
        hd_cnt[hd] = hd_cnt.get(hd, 0) + 1
        sec_cnt[sec] = sec_cnt.get(sec, 0) + 1
        for b in best.get("baskets") or []:
            b_cnt[b] = b_cnt.get(b, 0) + 1

    # Order remaining overflow by base ERV descending
    rem.sort(key=lambda c: (-float(c["erv_score"]), c["name"]))
    return chosen, rem


def _theme_notes(baskets: list[dict], feats: dict[str, dict], rets: pd.DataFrame, as_of_ts: pd.Timestamp,
                 spy_ext: float, ext_mode: str | None) -> list[dict]:
    """Read-only coordinated thematic basket moves for MARKET.md context (never compete for stock slots)."""
    notes: list[dict] = []
    for b in baskets:
        members = [m["symbol"] for m in b["members"]]
        if any(s not in feats for s in members) or b["hedge"] not in rets:
            continue
        spread = rets[members].mean(axis=1, skipna=False) - rets[b["hedge"]]
        clean = spread.dropna()
        if len(clean) < 25 or clean.index[-1] != as_of_ts:
            continue
        sd = float(clean.iloc[-21:-1].std())
        today = float(clean.iloc[-1])
        if not sd or np.isnan(sd) or sd <= 0:
            continue
        # Require strong coordinated breadth (>=70%) and >=2.0 sd spread move
        m_rets = [float(feats[s]["ret_1d"]) for s in members]
        sign = 1 if today > 0 else -1
        breadth = sum(1 for r in m_rets if r * sign > 0) / len(m_rets)
        today_sd = today / sd
        if abs(today_sd) >= 2.0 and breadth >= 0.70:
            notes.append({
                "name": b["name"], "hedge": b["hedge"], "direction": "long" if sign > 0 else "short",
                "today": round(today, 5), "today_sd": round(today_sd, 2), "breadth": round(breadth, 2),
                "summary": f"{b['name']} vs {b['hedge']}: {screen._pct(today)} ({today_sd:+.1f} sd, {breadth:.0%} member breadth)",
            })
        elif ext_mode:
            ext_hit = screen._live_basket_hit(b, feats, spread, spy_ext, ext_mode)
            if ext_hit:
                notes.append({
                    "name": b["name"], "hedge": b["hedge"], "direction": ext_hit["direction"],
                    "today": round(float(ext_hit["numbers"]["today"]), 5),
                    "today_sd": round(float(ext_hit["numbers"]["today_sd"]), 2),
                    "breadth": float(ext_hit["numbers"]["breadth"]),
                    "summary": ext_hit["why"],
                })
    notes.sort(key=lambda x: -abs(x["today_sd"]))
    return notes[:6]


def _every_hit_v8(all_active: list[dict], top: list[dict], rest: list[dict], killed: list[dict],
                  in_book_list: list[dict], again: list[dict], held_back: list[dict],
                  feats: dict[str, dict], cap_doc: dict) -> dict:
    """Save EVERY v8 hit (listed, bouncer_killed, list_full, in_book, judged_recently, held_back) for hits.csv."""
    from .paper import rules

    where = {id(c): "listed" for c in top}
    for c in rest:
        where[id(c)] = "list_full"
    rows, prices = [], {}

    def add(c: dict, status: str, rank: int | None) -> None:
        sides = rules._sides(c)
        row = {k: c[k] for k in ("name", "kind", "setup", "direction", "strength", "why", "adjust", "hedge", "hedge_fit",
                                 "numbers", "next_earnings", "also", "baskets", "screen_tier", "fresh",
                                 "channel", "sector", "tape_energy", "bouncer_m", "bouncer_why", "erv_score", "marg_erv")
               if k in c}
        row.update({
            "status": status,
            "rank": rank,
            "score": round(float(c.get("erv_score") if c.get("erv_score") is not None else screen._score(c)), 3),
            "door": c.get("door") or screen.route_of(c["setup"], c["kind"])[0],
            "route": c.get("route") or screen.route_of(c["setup"], c["kind"])[1],
            "tier": universe.cap_tier(c["name"], c["kind"]),
            "market_cap": caps_mod.of(c["name"], c["kind"], cap_doc),
            "market_cap_as_of": (cap_doc.get("caps", {}).get(c["name"]) or {}).get("as_of"),
            "long": sides[0] if sides else [],
            "short": sides[1] if sides else [],
            "plan": rules.default_plan(c) if sides else None,
        })
        for sym in [*row["long"], *row["short"]]:
            f = feats.get(sym) or {}
            if (o := f.get("overnight")) and o.get("price"):
                prices[sym] = o["price"]
            elif (x := f.get("live")) and x.get("price"):
                prices[sym] = x["price"]
        rows.append(row)

    for rank, c in enumerate(top, 1):
        add(c, "listed", rank)
    for offset, c in enumerate(rest, len(top) + 1):
        add(c, "list_full", offset)
    for c in killed:
        add(c, "bouncer_killed", None)
    for c in in_book_list:
        add(c, "in_book", None)
    for c in again:
        add(c, "judged_recently", None)
    for c in held_back:
        add(c, "earnings_next_session", None)
    f_spy = feats.get("SPY") or {}
    if (o := f_spy.get("overnight")) and o.get("price"):
        prices["SPY"] = o["price"]
    elif (x := f_spy.get("live")) and x.get("price"):
        prices["SPY"] = x["price"]
    return {"hits": rows, "prices": prices}


def run_v8(frame: pd.DataFrame, live_: dict | None = None, edgar_events: dict | None = None, *,
           bounce: bool | None = None, bouncer_runner=None, excerpt_fetcher=None) -> dict:
    """Run the v8 two-channel screen + Stage-0 bouncer + submodular ERV candidate selector."""
    from . import profiles, smallcap

    prof = profiles.active()
    sc_map = smallcap.stocks() if prof.name == "smallcap" else {}
    groups = screen._groups()
    baskets = basket_library()["baskets"]
    as_of_ts = frame.loc[frame["symbol"] == "SPY", "date"].max()
    as_of = as_of_ts.date()
    frame = frame[frame["date"] <= as_of_ts]
    days = screen._Days(as_of)
    snaps, partial = (live_["snaps"], live_["partial"]) if live_ else ({}, {})
    swept = (live_ or {}).get("sweep")
    quotes = (swept or {}).get("quotes") or {}
    slot = (live_ or {}).get("slot")
    after_close = bool(live_) and snaps["SPY"]["phase"] == "post"
    reports = earnings.load().get("names", {})
    edgar_by_sym = (edgar_events or {}).get("by_symbol") or {}

    close = frame.pivot_table(index="date", columns="symbol", values="close").sort_index()
    rets = close.pct_change()
    spy_ret1 = float(rets["SPY"].iloc[-1])
    iwm_ret1 = float(rets["IWM"].iloc[-1]) if "IWM" in rets and np.isfinite(rets["IWM"].iloc[-1]) else None
    spy_q = quotes.get("SPY")
    if screen._usable(spy_q) is not None:
        spy_mid = (spy_q["bid"] + spy_q["ask"]) / 2
        spy_overnight = spy_mid / float(close["SPY"].iloc[-1]) - 1
    else:
        spy_overnight = 0.0
    r60 = rets.iloc[-60:]

    prev_ts = pd.Timestamp(journal.previous_trading_day(as_of))
    raw_found: list[dict] = []
    held_back: list[dict] = []
    feats: dict[str, dict] = {}
    corp_killed: list[str] = []

    # Deterministic Sharadar corporate-action hygiene (cash buyouts, delistings, splits, spinoffs)
    all_frame_syms = [str(s) for s in frame["symbol"].unique() if s not in ETFS and s not in BARS_ONLY]
    try:
        corp_map = meridian.corporate_actions(all_frame_syms, as_of, lookback_days=90, forward_days=14 if live_ else 0)
    except Exception as e:  # noqa: BLE001
        log.debug("screen_v8_meridian_actions_failed error=%r", e)
        corp_map = {}

    for sym, df in frame.groupby("symbol"):
        sym_max = df["date"].max()
        if sym_max != as_of_ts:
            if not (live_ and sym_max >= prev_ts and (sym in edgar_by_sym or sym in snaps)):
                continue
        f = screen._features(df)
        if f is None:
            continue
        fit_spy = screen._fit(r60[sym], r60["SPY"]) if (sym != "SPY" and sym in r60 and "SPY" in r60) else None
        beta_spy = max(0.0, min(fit_spy["beta_60d"], 3.0)) if fit_spy else 1.0
        f["beta_spy"] = beta_spy
        f["ret_1d_beta_adj"] = float(f["ret_1d"] - beta_spy * spy_ret1)
        if live_:
            f["partial"] = partial.get(sym)
            f["live"] = screen._live_of(sym, f, snaps.get(sym), reports)
            if quotes and sym_max == as_of_ts:
                f["overnight"] = screen._overnight_of(
                    quotes.get(sym), f["close"], f["atr_pct"], spy_overnight, swept["at"],
                    beta_spy=beta_spy, gap_sd=f.get("gap_sd_120d"),
                )
        feats[sym] = f
        if sym in ETFS or sym in BARS_ONLY:
            continue
        ca = corp_map.get(sym)
        if ca and ca.get("kill"):
            corp_killed.append(sym)
            continue
        hedge, fit = screen._pick_hedge(
            sym, r60, groups[sym][0]["hedge"] if sym in groups else None,
            default_hedge=prof.default_hedge, min_corr=prof.min_hedge_corr,
        )
        h_series = rets[hedge] if hedge in rets else rets[prof.benchmark] if prof.benchmark in rets else rets["SPY"]
        h_ret1 = float(h_series.iloc[-1]) if not h_series.empty and np.isfinite(h_series.iloc[-1]) else spy_ret1
        cand = _symbol_candidate(
            sym, f, hedge, fit, h_series, h_ret1, reports, days,
            edgar_hits=edgar_by_sym.get(sym), groups=groups, slot=slot,
            min_dollar_volume=prof.min_dollar_volume, min_atr_pct=prof.min_atr_pct,
            smallcap_info=sc_map.get(sym) if prof.name == "smallcap" else None,
            corp_action=ca,
        )
        if cand is None:
            continue
        # Attach strictly PIT SEC equity-offering/distress & balance-sheet primary alerts from Meridian cache
        try:
            is_bio = bool(cand.get("biotech"))
            dd = meridian.dilution_distress(sym, as_of, takedown_days=14, distress_days=14)
            if dd.get("has_takedown_30d"):
                t0 = dd["takedowns"][0]
                tag = f"SEC {t0['form']} offering filed {t0['filed']}"
                cand["dilution_alert"] = tag
                cand["also"].append(f"dilution:{t0['form']}")
                cand["why"] = f"{cand['why']}; {tag}"
            elif dd.get("has_shelf_90d"):
                recent_asr = [s for s in dd["shelves"] if s["form"] == "S-3ASR" and s["filed"] >= (as_of - pd.Timedelta(days=14)).isoformat()]
                if recent_asr:
                    s0 = recent_asr[0]
                    tag = f"SEC {s0['form']} auto-shelf filed {s0['filed']}"
                    cand["dilution_alert"] = tag
                    cand["also"].append("dilution:S-3ASR")
                    cand["why"] = f"{cand['why']}; {tag}"
            if dd.get("has_distress_30d"):
                d0 = dd["distress"][0]
                itm = f" {d0['items']}" if d0.get("items") else ""
                tag = f"SEC {d0['form']}{itm} distress filed {d0['filed']}"
                if is_bio and "3.02" in (d0.get("items") or ""):
                    tag += " (biotech PIPE — verify clinical catalyst before shorting)"
                cand["distress_alert"] = tag
                cand["also"].append(f"distress:{d0['form']}")
                cand["why"] = f"{cand['why']}; {tag}"
            fc = meridian.fundamental_card(sym, as_of)
            if fc:
                runway = fc.get("cash_runway_qtrs")
                dil = fc.get("share_dilution_yoy")
                if runway is not None and runway <= 6.0 and not is_bio:
                    cand["also"].append(f"low_runway:{runway:.1f}Q")
                    cand["why"] = f"{cand['why']}; SEC 10-Q cash runway ~{runway:.1f}Q"
                if dil is not None and dil >= 0.15:
                    cand["also"].append(f"dilution_yoy:{dil * 100:+.0f}%")
                    cand["why"] = f"{cand['why']}; SEC 10-Q share count {dil * 100:+.0f}% YoY"
        except Exception as e:  # noqa: BLE001
            log.debug("screen_v8_meridian_dilution_failed symbol=%s error=%r", sym, e)
        # Hold back non-disclosure hits reporting inside the next session
        nxt = cand.get("next_earnings")
        out_already = after_close and nxt and nxt["date"] == as_of.isoformat() and nxt["when"] == "after_close"
        if nxt and nxt["sessions_away"] is not None and nxt["sessions_away"] <= 1 and not cand["channel"].startswith("A") and not out_already:
            held_back.append({**cand, "held_back": f"reports {nxt['date']} {nxt['when'].replace('_', ' ')}, inside the next session"})
            continue
        raw_found.append(cand)

    # Freshness vs immediately preceding saved hits file
    prev_keys = screen._prev_hit_keys(live_["session"], slot) if live_ else set()
    seed = f"{live_['session'].isoformat()}:{slot}" if live_ else as_of.isoformat()
    for c in raw_found:
        c["fresh"] = (c["name"], c["setup"], c["direction"]) not in prev_keys

    # Operational filters: in_book and judged_recently (kept separate for reporting & hits.csv)
    in_book_map = screen._book_names(days.sessions, as_of)
    judged_map = screen._judged(live_["session"]) if live_ else None
    active: list[dict] = []
    held_raw: list[dict] = []
    held_summary: list[dict] = []
    again_raw: list[dict] = []
    again_summary: list[dict] = []

    for c in raw_found:
        if c["name"] in in_book_map:
            held_raw.append(c)
            held_summary.append({**{k: c[k] for k in ("name", "kind", "setup", "direction", "why")},
                                 "score": c["tape_energy"], "in_book": in_book_map[c["name"]]})
            continue
        if judged_map and c["name"] in judged_map and (why := screen._judged_already(c, judged_map[c["name"]])):
            again_raw.append(c)
            again_summary.append({**{k: c[k] for k in ("name", "kind", "setup", "direction", "why")},
                                  "score": c["tape_energy"], "judged": why})
            continue
        active.append(c)

    # Load market caps once for ERV & bouncer context
    cap_doc = caps_mod.load()
    cap_map = {c["name"]: caps_mod.of(c["name"], "stock", cap_doc) for c in active}

    # Step 2A: Stage-0 Headline Bouncer (enabled by default on live passes; off on nightly `build()` unless asked)
    do_bounce = bool(live_) if bounce is None else bool(bounce)
    if do_bounce and active:
        sess_s = live_["session"].isoformat() if live_ else days.next.isoformat()
        survivors, killed, bouncer_meta = bounce_hits(
            active, sess_s, slot or "nightly", caps=cap_map, runner=bouncer_runner, excerpt_fetcher=excerpt_fetcher,
        )
    else:
        survivors, killed, bouncer_meta = active, [], {"ran": False, "reason": "disabled"}

    # Step 2B: Compute unified Expected Research Value (ERV)
    for c in survivors:
        c["erv_score"] = compute_erv(c, cap_map.get(c["name"]), channel_a_boost=prof.channel_a_erv_boost)
        c["score"] = c["erv_score"]
    for c in killed:
        c["erv_score"] = 0.0
        c["score"] = 0.0

    # Step 2C: Greedy submodular sector-diverse selection + dynamic early stopping
    top, rest = select_candidates(survivors, max_k=prof.max_candidates, floor=MIN_MARGINAL_ERV)

    # Night pass overnight spread annotations (does not drop; queues wide/quiet takes for 8:35 AM CT)
    check = (live_ or {}).get("check")
    dropped: dict[str, dict] = {}
    if check and top:
        dropped = check(top) or {}

    # Hidden pre-shuffle selection rank; shuffle presentation order on live passes
    for idx, c in enumerate(top, 1):
        c["screen_rank"] = idx
    presented = list(top)
    if live_ and len(presented) > 1:
        random.Random(f"present|{seed}").shuffle(presented)
    for pos, c in enumerate(presented, 1):
        c["display_rank"] = pos

    counts: dict[str, int] = {}
    route_counts: dict[str, int] = {}
    for c in survivors:
        counts[c["setup"]] = counts.get(c["setup"], 0) + 1
        route_counts[c["route"]] = route_counts.get(c["route"], 0) + 1
    dropped_by_cap: dict[str, int] = {}
    for c in rest:
        dropped_by_cap[c["route"]] = dropped_by_cap.get(c["route"], 0) + 1

    # Read-only thematic basket moves for MARKET.md context
    spy_live = (feats.get("SPY") or {}).get("live")
    spy_ext = spy_overnight if quotes else (spy_live["move"] if spy_live and spy_live["phase"] != "regular" else 0.0)
    ext_mode = "overnight" if quotes else ("extended" if (spy_live and spy_live["phase"] != "regular") else None)
    themes = _theme_notes(baskets, feats, rets, as_of_ts, spy_ext, ext_mode)

    liquid = {s for s, f in feats.items() if s not in ETFS and f["usd_volume"] >= prof.min_dollar_volume}
    upcoming = []
    for s in liquid:
        n = screen._next_report(s, reports, days)
        if n and n["sessions_away"] is not None and n["sessions_away"] <= 5:
            upcoming.append({"symbol": s, "date": n["date"], "when": n["when"], "sessions_away": n["sessions_away"],
                             "baskets": [b["name"] for b in groups.get(s, [])], "usd_volume": round(feats[s]["usd_volume"])})
    upcoming.sort(key=lambda r: (r["sessions_away"], -r["usd_volume"]))

    brief_path = journal.JOURNAL / "briefs" / f"{as_of}.json"
    if not brief_path.exists():
        brief_path = journal.SHARED_REFERENCE.parent / "briefs" / f"{as_of}.json"
    calendar = json.loads(brief_path.read_text()).get("forced_flows", {}).get("calendar", {}) if brief_path.exists() else {}
    events = [{"event": k, **v} for k, v in calendar.items() if isinstance(v, dict) and v.get("sessions_away", 99) <= 5]
    edgar_meta = ({k: v for k, v in edgar_events.items() if k != "by_symbol"} if edgar_events else None)

    return {
        "as_of": as_of.isoformat(),
        "built_at": datetime.now(NY).isoformat(timespec="seconds"),
        "bars_settled": journal._bars_settled(as_of),
        "next_session": days.next.isoformat(),
        "profile": prof.name,
        "benchmark": prof.benchmark,
        "screen_version": "v8",
        "screened": len(feats),
        "hits_by_setup": counts,
        "hits_by_route": route_counts,
        "dropped_by_cap": dropped_by_cap,
        "spy_ret_1d": round(spy_ret1, 5),
        **({"iwm_ret_1d": round(iwm_ret1, 5)} if iwm_ret1 is not None else {}),
        "shuffled": bool(live_),
        "candidates": presented,
        "more": [{k: c[k] for k in ("name", "kind", "setup", "channel", "sector", "door", "route",
                                    "screen_tier", "fresh", "direction", "score", "tape_energy",
                                    "bouncer_m", "bouncer_why", "why") if k in c} for c in rest[:MORE]],
        "held_back": held_back,
        "in_book": held_summary,
        "judged_recently": again_summary,
        "theme_notes": themes,
        "bouncer": bouncer_meta,
        "earnings_ahead": upcoming[:40],
        "calendar_ahead": events,
        "regime": screen._regime_notes(as_of),
        **({"edgar": edgar_meta} if edgar_meta is not None else {}),
        **({"overnight": check.report(dropped)} if check else {}),
        **({"overnight_sweep": screen._sweep_report(swept, feats, spy_overnight)} if swept is not None else {}),
        **({"_hits": _every_hit_v8(survivors, top, rest, killed, held_raw, again_raw, held_back, feats, cap_doc)} if live_ else {}),
    }
