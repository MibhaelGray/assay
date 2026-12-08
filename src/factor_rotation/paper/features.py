"""Point-in-time intraday 5m microstructure + daily bar feature store & quantitative IC backtester (`fr features`).

Extracts strictly pre-verdict microstructure features for every candidate in a frozen live screen:
  - From 5-minute bars (`data/bars_5m/`): TWAP drift, VWAP drift (when volume present), opening-30m vs
    rest-of-day return, afternoon drift (12:00 -> close), final-hour return & volume share, intraday
    close-in-range position, fraction of afternoon bars above TWAP, and afternoon relative strength vs hedge.
  - From daily OHLCV bars (`data/bars_daily/`): close-in-range position, overnight gap %, open-to-close
    follow-through, volume surge vs 20d norm, and true-range expansion vs ATR.
  - From SEC EDGAR screen metadata: structured flags (discretionary Form 4 vs 10b5-1, 8-K item tier).

Everything is archived point-in-time under `data/features/<session>-<pass>.json` (or `journal/features/`
with `--journal`) and tested quantitatively (`fr features study`) BEFORE promoting any feature to the judge.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime
from pathlib import Path
from statistics import mean

import numpy as np
import pandas as pd

from .. import bars, journal, meridian, profiles, storage
from ..analytics.technicals import atr
from ..config import NY
from . import learn, proposals, replay

log = logging.getLogger(__name__)

ROOT = profiles.active().features_path

# Features evaluated in `study_features()`. `signed=True` multiplies the feature by (+1 long / -1 short)
# so positive IC means "confirming institutional flow in the candidate's direction predicts higher returns".
STUDY_SPECS: list[tuple[str, str, bool]] = [
    ("intraday_close_pos_signed", "5m Close-in-Range (aligned with direction)", False),
    ("twap_drift", "5m Close vs Session TWAP (signed)", True),
    ("vwap_drift", "5m Close vs Session VWAP (signed)", True),
    ("afternoon_drift", "5m Afternoon Drift 12:00->Close (signed)", True),
    ("rest_of_day_ret", "5m Post-10:00 AM Follow-Through (signed)", True),
    ("first_30m_ret", "5m Opening 30m Pop 09:30->10:00 (signed)", True),
    ("last_hour_ret", "5m Final-Hour Return 14:55->Close (signed)", True),
    ("last_hour_vol_share", "5m Final-Hour Volume Share", False),
    ("pct_bars_above_twap_pm_signed", "5m % Afternoon Bars Above TWAP (aligned)", False),
    ("pm_rel_vs_hedge", "5m Afternoon Drift vs Hedge ETF (signed)", True),
    ("daily_close_pos_signed", "Daily Close-in-Range (aligned with direction)", False),
    ("open_to_close_ret", "Daily Open-to-Close Follow-Through (signed)", True),
    ("gap_pct", "Daily Overnight Gap % (signed)", True),
    ("vol_surge_20d", "Daily Volume / 20d Average", False),
    ("range_vs_atr", "Daily Range / 14d ATR", False),
    # Meridian strictly point-in-time fundamental, dilution, positioning & credit features
    ("meridian_log_mcap", "Meridian Log10 Market Cap (PIT Daily)", False),
    ("meridian_ps", "Meridian Price/Sales (signed)", True),
    ("meridian_rev_yoy", "Meridian SF1 TTM Revenue YoY (signed)", True),
    ("meridian_gross_margin", "Meridian SF1 Gross Margin (signed)", True),
    ("meridian_net_cash_mcap", "Meridian SF1 Net Cash / MCap (signed)", True),
    ("meridian_fcf_yield", "Meridian SF1 FCF Yield (signed)", True),
    ("meridian_share_dilution_yoy", "Meridian SF1 YoY Share Dilution (signed)", True),
    ("meridian_has_takedown_30d", "Meridian 424B5/424B3 Offering <=30d (signed)", True),
    ("meridian_has_distress_30d", "Meridian 8-K Distress/NT <=30d (signed)", True),
    ("meridian_rev_breadth_4w", "Meridian Nasdaq 4w EPS Rev Breadth (signed)", True),
    ("meridian_borrow_fee_pct", "Meridian IBKR Borrow Fee % (signed)", True),
    ("meridian_borrow_fee_chg_5d", "Meridian IBKR Borrow Fee 5d Chg (signed)", True),
    ("meridian_finra_dtc", "Meridian FINRA Days-to-Cover (signed)", True),
    ("meridian_finra_si_chg", "Meridian FINRA Short Interest Chg (signed)", True),
    ("meridian_hy_oas_chg_5d", "Meridian FRED HY OAS 5d Chg (signed)", True),
    ("meridian_vix_vxv_ratio", "Meridian FRED VIX/VXV Term Ratio (signed)", True),
]


def _root(out_dir: Path | None = None) -> Path:
    return out_dir or ROOT


def _parse_ts(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.astimezone(NY) if dt.tzinfo else dt.replace(tzinfo=NY)
    except ValueError:
        return None


def extract_intraday_features(ix_df: pd.DataFrame | None, as_of_dt: datetime, *,
                              hedge_df: pd.DataFrame | None = None) -> dict:
    """Compute strictly point-in-time 5m microstructure features using bars with `bar_time <= as_of_dt`.

    Picks the most recent regular trading session that has >= 12 five-minute bars at or before `as_of_dt`
    (so night/pre-market passes inspect the just-completed regular session, while midday passes inspect
    today's regular session up to the pass timestamp).
    """
    if ix_df is None or ix_df.empty:
        return {}
    # Strictly no lookahead: drop any bar starting after as_of_dt (or whose 5m close hasn't completed).
    sub = ix_df[ix_df.index <= as_of_dt]
    if sub.empty:
        return {}
    # Restrict to regular market hours 09:30..15:55 ET
    hm = sub.index.hour * 60 + sub.index.minute
    reg = sub[(hm >= 9 * 60 + 30) & (hm <= 16 * 60)]
    if reg.empty:
        return {}
    # Pick the latest session with enough bars (>= 12 bars = 1 hour)
    dates = pd.Series(reg.index.date, index=reg.index)
    chosen_day = None
    for d in sorted(dates.unique(), reverse=True):
        if int((dates == d).sum()) >= 12:
            chosen_day = d
            break
    if chosen_day is None:
        return {}
    day = reg[dates == chosen_day].sort_index()
    c = day["close"].to_numpy(float)
    if len(c) < 12 or c[0] <= 0 or c[-1] <= 0:
        return {}
    h_arr = day["high"].to_numpy(float) if "high" in day.columns and day["high"].notna().any() else c
    l_arr = day["low"].to_numpy(float) if "low" in day.columns and day["low"].notna().any() else c
    o_val = float(day["open"].iloc[0]) if "open" in day.columns and pd.notna(day["open"].iloc[0]) and day["open"].iloc[0] > 0 else float(c[0])
    hi, lo = float(np.nanmax(h_arr)), float(np.nanmin(l_arr))
    close_last = float(c[-1])
    twap = float(np.nanmean(c))

    day_hm = day.index.hour * 60 + day.index.minute
    out: dict[str, object] = {
        "ix_session": chosen_day.isoformat(),
        "ix_bars": int(len(day)),
        "twap_drift": round(close_last / twap - 1.0, 5) if twap > 0 else None,
        "intraday_close_pos": round((close_last - lo) / (hi - lo), 4) if hi > lo else 0.5,
    }

    # True VWAP + final-hour volume share when 5m volume is present
    if "volume" in day.columns and day["volume"].notna().any():
        vol = np.nan_to_num(day["volume"].to_numpy(float), nan=0.0)
        tot_vol = float(vol.sum())
        if tot_vol > 0:
            vwap = float(np.sum(c * vol) / tot_vol)
            out["vwap_drift"] = round(close_last / vwap - 1.0, 5) if vwap > 0 else None
            lh_mask = day_hm >= 15 * 60
            if lh_mask.any():
                out["last_hour_vol_share"] = round(float(vol[lh_mask].sum() / tot_vol), 4)

    # Opening 30m (09:30 -> 10:00) vs rest-of-day (10:00 -> last)
    m_10 = np.where(day_hm >= 10 * 60)[0]
    if len(m_10) > 0:
        i10 = int(m_10[0])
        if c[i10] > 0 and o_val > 0:
            out["first_30m_ret"] = round(float(c[i10] / o_val - 1.0), 5)
            if i10 < len(c) - 1:
                out["rest_of_day_ret"] = round(float(close_last / c[i10] - 1.0), 5)

    # Afternoon drift (12:00 -> last) & % of afternoon bars above session TWAP
    m_12 = np.where(day_hm >= 12 * 60)[0]
    pm_drift = None
    if len(m_12) >= 3:
        i12 = int(m_12[0])
        if c[i12] > 0:
            pm_drift = float(close_last / c[i12] - 1.0)
            out["afternoon_drift"] = round(pm_drift, 5)
        pm_c = c[i12:]
        out["pct_bars_above_twap_pm"] = round(float(np.mean(pm_c > twap)), 4)

    # Final hour return (14:55 -> last)
    m_15 = np.where(day_hm >= 14 * 60 + 55)[0]
    if len(m_15) >= 2:
        i15 = int(m_15[0])
        if c[i15] > 0:
            out["last_hour_ret"] = round(float(close_last / c[i15] - 1.0), 5)

    # Afternoon relative strength vs hedge ETF (on the exact same session & cutoff!)
    if pm_drift is not None and hedge_df is not None and not hedge_df.empty:
        hsub = hedge_df[hedge_df.index <= as_of_dt]
        hday = hsub[hsub.index.date == chosen_day].sort_index()
        if not hday.empty:
            hhm = hday.index.hour * 60 + hday.index.minute
            hm12 = np.where((hhm >= 12 * 60) & (hhm <= 16 * 60))[0]
            if len(hm12) >= 3:
                hc = hday["close"].to_numpy(float)
                h0, h1 = float(hc[hm12[0]]), float(hc[hm12[-1]])
                if h0 > 0 and h1 > 0:
                    out["pm_rel_vs_hedge"] = round(pm_drift - (h1 / h0 - 1.0), 5)
    return out


def extract_daily_microstructure(daily_df: pd.DataFrame | None, as_of_day: date) -> dict:
    """Strictly point-in-time daily OHLCV microstructure (`date <= as_of_day`)."""
    if daily_df is None or daily_df.empty:
        return {}
    s = daily_df[pd.to_datetime(daily_df["date"]).dt.date <= as_of_day].sort_values("date").reset_index(drop=True)
    if len(s) < 22:
        return {}
    o = float(s["open"].iloc[-1])
    h = float(s["high"].iloc[-1])
    lo = float(s["low"].iloc[-1])
    c = float(s["close"].iloc[-1])
    prev_c = float(s["close"].iloc[-2])
    v = float(s["volume"].iloc[-1])
    v20 = float(s["volume"].iloc[-21:-1].mean())
    a_ser = atr(s)
    a_val = float(a_ser.iloc[-2]) if len(a_ser) >= 2 and pd.notna(a_ser.iloc[-2]) else None
    return {
        "daily_date": pd.to_datetime(s["date"].iloc[-1]).strftime("%Y-%m-%d"),
        "daily_close_pos": round((c - lo) / (h - lo), 4) if h > lo else 0.5,
        "gap_pct": round(o / prev_c - 1.0, 5) if prev_c > 0 else None,
        "open_to_close_ret": round(c / o - 1.0, 5) if o > 0 else None,
        "vol_surge_20d": round(v / v20, 3) if v20 > 0 else None,
        "range_vs_atr": round((h - lo) / a_val, 3) if a_val and a_val > 0 else None,
    }


def _add_aligned_features(feats: dict, direction: str) -> dict:
    """Add direction-aligned `[0, 1]` positioning metrics (`1.0` = strongest confirmation in trade direction)."""
    out = dict(feats)
    is_short = (direction == "short")
    for k in ("intraday_close_pos", "daily_close_pos", "pct_bars_above_twap_pm"):
        if out.get(k) is not None:
            v = float(out[k])
            out[f"{k}_signed"] = round(1.0 - v if is_short else v, 4)
    return out


def extract_meridian_features(symbol: str, as_of_dt: datetime, *, credit_reg: dict | None = None) -> dict:
    """Strictly point-in-time (`available_at <= as_of_dt`, `datekey <= as_of_day`) Meridian quant features."""
    out: dict[str, object] = {}
    try:
        fc = meridian.fundamental_card(symbol, as_of_dt)
        if fc:
            if fc.get("market_cap_usd") and fc["market_cap_usd"] > 0:
                out["meridian_log_mcap"] = round(math.log10(float(fc["market_cap_usd"])), 4)
            for src, dst in (
                ("ps", "meridian_ps"),
                ("evebitda", "meridian_ev_ebitda"),
                ("rev_yoy", "meridian_rev_yoy"),
                ("gross_margin", "meridian_gross_margin"),
                ("net_cash_to_mcap", "meridian_net_cash_mcap"),
                ("fcf_yield", "meridian_fcf_yield"),
                ("share_dilution_yoy", "meridian_share_dilution_yoy"),
                ("cash_runway_qtrs", "meridian_cash_runway_qtrs"),
            ):
                if fc.get(src) is not None:
                    out[dst] = float(fc[src])
        dd = meridian.dilution_distress(symbol, as_of_dt)
        if dd:
            out["meridian_has_takedown_30d"] = 1.0 if dd.get("has_takedown_30d") else 0.0
            out["meridian_has_shelf_90d"] = 1.0 if dd.get("has_shelf_90d") else 0.0
            out["meridian_has_distress_30d"] = 1.0 if dd.get("has_distress_30d") else 0.0
        pos = meridian.positioning(symbol, as_of_dt)
        if pos:
            for src, dst in (
                ("rev_breadth_4w", "meridian_rev_breadth_4w"),
                ("borrow_fee_pct", "meridian_borrow_fee_pct"),
                ("borrow_fee_chg_5d", "meridian_borrow_fee_chg_5d"),
                ("borrow_avail_chg_5d", "meridian_borrow_avail_chg_5d"),
                ("finra_dtc", "meridian_finra_dtc"),
                ("finra_si_chg", "meridian_finra_si_chg"),
                ("smallcap_spread_bps", "meridian_smallcap_spread_bps"),
                ("etf_weight_chg", "meridian_etf_weight_chg"),
            ):
                if pos.get(src) is not None:
                    out[dst] = float(pos[src])
        if credit_reg:
            for src, dst in (
                ("hy_oas", "meridian_hy_oas"),
                ("hy_oas_chg_5d", "meridian_hy_oas_chg_5d"),
                ("vix_vxv_ratio", "meridian_vix_vxv_ratio"),
            ):
                if credit_reg.get(src) is not None:
                    out[dst] = float(credit_reg[src])
    except Exception as e:  # noqa: BLE001
        log.debug("extract_meridian_features_failed symbol=%s error=%r", symbol, e)
    return out


def extract_pass_features(session: str, slot: str, *, out_dir: Path | None = None,
                          daily_by_sym: dict[str, pd.DataFrame] | None = None,
                          ix_by_sym: dict[str, pd.DataFrame] | None = None) -> dict:
    """Extract and archive point-in-time granular features for every candidate in `journal/screens/live/<session>-<slot>.json`."""
    sc_path = journal.JOURNAL / "screens" / "live" / f"{session}-{slot}.json"
    if not sc_path.exists():
        raise FileNotFoundError(f"missing frozen live screen: {sc_path}")
    screen = json.loads(sc_path.read_text())
    as_of_dt = _parse_ts(screen.get("prices_at") or screen.get("built_at")) or datetime.fromisoformat(f"{session}T16:00:00-05:00").astimezone(NY)
    as_of_day = date.fromisoformat(screen.get("as_of") or session)
    cands = screen.get("candidates") or []

    need_syms = sorted({
        *(c["name"] for c in cands if c.get("kind") in ("stock", "etf")),
        *(c["hedge"] for c in cands if c.get("hedge")),
        "SPY",
    })
    if daily_by_sym is None:
        px = bars.load(need_syms)
        daily_by_sym = {str(s): df for s, df in px.groupby("symbol")} if not px.empty else {}
    if ix_by_sym is None:
        ix_by_sym = bars.load_intraday_frame(need_syms)

    credit_reg = meridian.credit_regime(as_of_dt)
    cand_feats: dict[str, dict] = {}
    ix_cov = 0
    daily_cov = 0
    meridian_cov = 0
    for c in cands:
        nm = c["name"]
        if c.get("kind") not in ("stock", "etf"):
            continue
        hedge = c.get("hedge") or "SPY"
        h_df = ix_by_sym[hedge] if hedge in ix_by_sym else ix_by_sym.get("SPY")
        ix_f = extract_intraday_features(ix_by_sym.get(nm), as_of_dt, hedge_df=h_df)
        dy_f = extract_daily_microstructure(daily_by_sym.get(nm), as_of_day)
        md_f = extract_meridian_features(nm, as_of_dt, credit_reg=credit_reg) if c.get("kind") == "stock" else {}
        if ix_f:
            ix_cov += 1
        if dy_f:
            daily_cov += 1
        if md_f:
            meridian_cov += 1
        merged = _add_aligned_features({**dy_f, **ix_f, **md_f}, c.get("direction") or "long")
        merged["setup"] = c.get("setup")
        merged["direction"] = c.get("direction")
        merged["hedge"] = c.get("hedge")
        merged["door"] = c.get("door")
        merged["route"] = c.get("route")
        cand_feats[nm] = merged

    doc = {
        "session": session,
        "pass": slot,
        "as_of_date": as_of_day.isoformat(),
        "as_of_ts": as_of_dt.isoformat(timespec="seconds"),
        "candidates": len(cand_feats),
        "intraday_covered": ix_cov,
        "daily_covered": daily_cov,
        "meridian_covered": meridian_cov,
        "features": cand_feats,
    }
    dest = _root(out_dir) / f"{session}-{slot}.json"
    storage.atomic_write_text(dest, json.dumps(doc, indent=1) + "\n")
    return {**doc, "path": str(dest)}


def build_all_passes(*, out_dir: Path | None = None) -> dict:
    """Build point-in-time feature files for every live screen under `journal/screens/live/`."""
    sc_dir = journal.JOURNAL / "screens" / "live"
    files = sorted(sc_dir.glob("*.json")) if sc_dir.exists() else []
    if not files:
        raise FileNotFoundError(f"no live screens under {sc_dir}")

    # Batch-load daily and 5m bars ONCE across all passes for speed
    all_syms: set[str] = {"SPY"}
    parsed_screens: list[tuple[str, str]] = []
    for f in files:
        if "-" not in f.stem:
            continue
        sess, _, slot = f.stem.rpartition("-")
        try:
            date.fromisoformat(sess)
            sc = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        parsed_screens.append((sess, slot))
        for c in sc.get("candidates") or []:
            if c.get("kind") in ("stock", "etf"):
                all_syms.add(c["name"])
            if c.get("hedge"):
                all_syms.add(c["hedge"])

    syms_list = sorted(all_syms)
    px = bars.load(syms_list)
    daily_by_sym = {str(s): df for s, df in px.groupby("symbol")} if not px.empty else {}
    ix_by_sym = bars.load_intraday_frame(syms_list)

    built = []
    for sess, slot in parsed_screens:
        res = extract_pass_features(sess, slot, out_dir=out_dir, daily_by_sym=daily_by_sym, ix_by_sym=ix_by_sym)
        built.append({
            "key": f"{sess}-{slot}",
            "candidates": res["candidates"],
            "intraday_covered": res["intraday_covered"],
            "daily_covered": res["daily_covered"],
        })
    return {
        "passes": len(built),
        "dir": str(_root(out_dir)),
        "total_candidates": sum(x["candidates"] for x in built),
        "total_intraday_covered": sum(x["intraday_covered"] for x in built),
        "total_daily_covered": sum(x["daily_covered"] for x in built),
        "details": built,
    }


def study_features(*, out_dir: Path | None = None, today: date | None = None,
                   cache_root: Path | None = None) -> dict:
    """Quantitative IC & quintile-spread study of archived point-in-time features vs. settled 5m-bar outcomes."""
    fdir = _root(out_dir)
    if not fdir.exists() or not list(fdir.glob("20*.json")):
        build_all_passes(out_dir=out_dir)

    feat_map: dict[tuple[str, str], dict] = {}
    for p in sorted(fdir.glob("20*.json")):
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        pk = f"{doc['session']}-{doc['pass']}"
        for nm, f in (doc.get("features") or {}).items():
            feat_map[(pk, nm)] = f

    live_props = [p for p in proposals.every() if p.get("kind") in ("stock", "etf")]
    scored = replay.score_proposals(live_props, today=today, cache_root=cache_root)
    usable = [
        r for r in scored
        if r.get("default_plan_bps") is not None and r.get("default_plan_mature")
        and (r["pass_key"], r["name"]) in feat_map
    ]

    results = []
    for col, label, signed in STUDY_SPECS:
        pairs: list[tuple[float, float, str]] = []
        for r in usable:
            f = feat_map[(r["pass_key"], r["name"])]
            val = f.get(col)
            if val is None or (isinstance(val, float) and math.isnan(val)):
                continue
            x = float(val) * (-1.0 if (signed and r["direction"] == "short") else 1.0)
            y = float(r["default_plan_bps"])
            pairs.append((x, y, r["pass_key"]))
        if len(pairs) < 20:
            continue
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        ic = learn._spearman(xs, ys)
        # Pass-level mean IC (controls for pass/day market moves)
        by_pass: dict[str, list[tuple[float, float]]] = {}
        for x, y, pk in pairs:
            by_pass.setdefault(pk, []).append((x, y))
        p_ics = [learn._spearman([a for a, _ in g], [b for _, b in g]) for g in by_pass.values() if len(g) >= 8]
        p_ics = [v for v in p_ics if v is not None]
        p_sd = learn._sample_sd(p_ics) if len(p_ics) >= 3 else None
        p_t = round(mean(p_ics) / (p_sd / math.sqrt(len(p_ics))), 2) if p_sd and p_sd > 0 else None

        # Top-quartile vs bottom-quartile default-plan bps spread
        order = sorted(pairs, key=lambda t: t[0])
        q = max(1, len(order) // 4)
        bot = [t[1] for t in order[:q]]
        top = [t[1] for t in order[-q:]]
        results.append({
            "feature": col,
            "label": label,
            "n": len(pairs),
            "pooled_ic": round(ic, 3) if ic is not None else None,
            "pass_ic": round(mean(p_ics), 3) if p_ics else None,
            "pass_ic_t": p_t,
            "pass_ic_pos": f"{sum(v > 0 for v in p_ics)}/{len(p_ics)}" if p_ics else "0/0",
            "top_q_bp": round(mean(top), 1),
            "bot_q_bp": round(mean(bot), 1),
            "spread_q_bp": round(mean(top) - mean(bot), 1),
            "top_q_win": round(sum(v > 0 for v in top) / len(top), 3),
        })

    results.sort(key=lambda r: abs(r["pass_ic"]) if r["pass_ic"] is not None else -1.0, reverse=True)
    out = {
        "generated_at": datetime.now(NY).isoformat(timespec="seconds"),
        "settled_candidates": len(usable),
        "features": results,
    }
    storage.atomic_write_text(fdir / "study.json", json.dumps(out, indent=1) + "\n")
    storage.atomic_write_text(fdir / "STUDY.md", format_study_md(out))
    return out


def format_study_md(res: dict) -> str:
    """Clean Markdown report for `fr features study`."""
    def _bp(v) -> str:
        return f"{v:+.1f}" if isinstance(v, (int, float)) else "—"

    def _ic(v) -> str:
        return f"{v:+.3f}" if isinstance(v, (int, float)) else "—"

    lines = [
        "# Point-in-Time Microstructure Feature IC Study",
        "",
        f"- **Updated:** `{res['generated_at']}` | **Settled stock/ETF candidates:** `{res['settled_candidates']}`",
        "- **Target:** Settled default-plan 5m-bar hedged return (bps). Positive IC = feature confirms direction.",
        "",
        "| Feature | N | Pass IC (t) | Pos Passes | Pooled IC | Top Q bp | Bot Q bp | Q4-Q1 Spread | Top Q Win |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in res["features"]:
        t_s = f"{r['pass_ic_t']:+.2f}" if r.get("pass_ic_t") is not None else "—"
        lines.append(
            f"| {r['label']} (`{r['feature']}`) | {r['n']} | **{_ic(r['pass_ic'])}** ({t_s}) | {r['pass_ic_pos']} | "
            f"{_ic(r['pooled_ic'])} | {_bp(r['top_q_bp'])} | {_bp(r['bot_q_bp'])} | **{_bp(r['spread_q_bp'])}** | {r['top_q_win']*100:.0f}% |"
        )
    return "\n".join(lines) + "\n"
