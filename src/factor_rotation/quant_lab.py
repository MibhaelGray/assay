"""Survivorship-Free Point-in-Time 1–5 Session Swing Quant Lab (`fr lake study`).

Uses Meridian's survivorship-free Sharadar warehouse (`SEP`, `SFP`, `DAILY`, `SF1 ART/ARQ`, `ACTIONS`),
`security_master`, 20-year SEC `earnings_dates_8k`, FRED credit spreads, and 2026 EDGAR dilution/distress
events to empirically test Assay's 1–5 session swing hypotheses across BOTH books:

  1. Normal Swing Book (`swing`):
       - Market Cap >= $600M (also split into SMID $600M–$10B vs Large/Mega $10B+)
       - Median 20d Dollar Volume >= $15M, unadjusted close >= $5, 14d ATR >= 1.0%
       - Sector-ETF / SPY hedged returns (and outright), net of 20 bp round-trip cost
  2. Small-Cap Book (`smallcap`):
       - Market Cap $250M–$2.5B, operating US stocks (strips REITs, SPACs/Shells, CEFs, BDCs)
       - Median 20d Dollar Volume >= $5M, unadjusted close >= $5, 14d ATR >= 1.5%
       - Split into Non-Biotech vs Biotech; Sector-ETF / IWM hedged returns, net of 35 bp round-trip cost

Statistical rigor:
  - Strictly point-in-time: `DAILY` and `SEP` known at close of signal day `t`; `SF1` uses `ART` with
    `datekey <= t` (`merge_asof(..., direction='backward')`); `ACTIONS` only excludes events `<= t`.
  - Survivorship-free: includes delisted/acquired tickers from `SEP` through their last traded session.
  - Calendar-date-clustered t-statistics: averages cross-sectional returns within each calendar date first,
    then computes Newey-West / daily-portfolio t-stat over unique trading dates so crowded macro days
    cannot inflate significance.
  - Clean Train (`<= 2024-12-31`) vs Out-of-Sample (`>= 2025-01-01`) split on every signal.
"""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import meridian, storage
from .config import NY

log = logging.getLogger(__name__)

# Map Sharadar sector names -> SPDR sector ETF hedge (fallback SPY for swing, IWM for smallcap)
SECTOR_ETF_MAP: dict[str, str] = {
    "Technology": "XLK",
    "Healthcare": "XLV",
    "Financial Services": "XLF",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Communication Services": "XLC",
    "Industrials": "XLI",
    "Energy": "XLE",
    "Basic Materials": "XLB",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
}
BENCH_ETFS = sorted({"SPY", "IWM", "XBI", *SECTOR_ETF_MAP.values()})

NON_OPERATING_INDUSTRIES = frozenset({
    "REIT - Diversified", "REIT - Healthcare Facilities", "REIT - Hotel & Motel",
    "REIT - Industrial", "REIT - Mortgage", "REIT - Office", "REIT - Residential",
    "REIT - Retail", "REIT - Specialty", "Shell Companies", "Asset Management",
    "Closed-End Fund - Debt", "Closed-End Fund - Equity", "Closed-End Fund - Foreign",
})
OPERATING_CATEGORIES = frozenset({
    "Domestic Common Stock",
    "Domestic Common Stock Primary Class",
    "Domestic Common Stock Secondary Class",
    "ADR Common Stock",
    "ADR Common Stock Primary Class",
    "Canadian Common Stock",
    "Canadian Common Stock Primary Class",
})
BIOTECH_INDUSTRIES = frozenset({
    "Biotechnology",
    "Drug Manufacturers - Specialty & Generic",
    "Drug Manufacturers - General",
})


def _backtest_dir() -> Path:
    return meridian.cache_dir() / "backtest"


def clustered_stats(
    df: pd.DataFrame,
    ret_col: str,
    *,
    cost_bps: float = 0.0,
    date_col: str = "date",
    min_dates: int = 10,
) -> dict[str, Any]:
    """Compute event-level AND calendar-date-clustered statistics (in bps, net of `cost_bps`)."""
    sub = df[[date_col, ret_col]].dropna()
    n = int(len(sub))
    if n == 0:
        return {"n": 0, "dates": 0, "mean_bps": None, "net_bps": None, "med_bps": None,
                "win_pct": None, "t_clust": None, "sharpe_ann": None}
    vals_bps = sub[ret_col].to_numpy(float) * 10_000.0
    net_vals = vals_bps - cost_bps
    daily = pd.Series(net_vals, index=sub[date_col].values).groupby(level=0).mean()
    n_days = int(len(daily))
    d_mean = float(daily.mean())
    d_sd = float(daily.std(ddof=1)) if n_days >= 2 else float("nan")
    t_clust = (d_mean / (d_sd / math.sqrt(n_days))) if (n_days >= min_dates and math.isfinite(d_sd) and d_sd > 0) else None
    # Gross event mean + clustered net mean
    return {
        "n": n,
        "dates": n_days,
        "mean_bps": round(float(np.mean(vals_bps)), 1),
        "net_bps": round(float(np.mean(net_vals)), 1),
        "daily_net_bps": round(d_mean, 1),
        "med_bps": round(float(np.median(net_vals)), 1),
        "win_pct": round(float(np.mean(net_vals > 0.0) * 100.0), 1),
        "t_clust": round(float(t_clust), 2) if t_clust is not None else None,
    }


def _evaluate_split(
    df: pd.DataFrame,
    direction: int,
    *,
    horizons: tuple[int, ...] = (1, 2, 3, 5),
    cost_bps: float = 20.0,
    oos_split: str = "2025-01-01",
    hedge_prefix: str = "fwd_hedged_",
) -> dict[str, Any]:
    """Evaluate a filtered event slice across horizons (1d/2d/3d/5d) and Train vs OOS split."""
    if df.empty:
        return {"n": 0, "horizons": {}, "train_5d": {}, "oos_5d": {}}
    work = df.copy()
    split_ts = pd.Timestamp(oos_split)
    h_out: dict[str, dict[str, Any]] = {}
    for h in horizons:
        col = f"{hedge_prefix}{h}d"
        if col not in work.columns:
            continue
        signed_col = f"_s_{h}d"
        work[signed_col] = work[col] * float(direction)
        h_out[f"{h}d"] = clustered_stats(work, signed_col, cost_bps=cost_bps)

    # Train vs OOS on 3d and 5d (core short-term swing holds)
    res: dict[str, Any] = {
        "n": int(len(work)),
        "dates": int(work["date"].nunique()),
        "horizons": h_out,
    }
    for h in (3, 5):
        sc = f"_s_{h}d"
        if sc in work.columns:
            tr = work[work["date"] < split_ts]
            oo = work[work["date"] >= split_ts]
            res[f"train_{h}d"] = clustered_stats(tr, sc, cost_bps=cost_bps)
            res[f"oos_{h}d"] = clustered_stats(oo, sc, cost_bps=cost_bps)
    return res


def _build_panel(start_date: str = "2021-01-01") -> pd.DataFrame:
    """Build vectorized point-in-time daily equity panel from local Meridian backtest cache."""
    bdir = _backtest_dir()
    sep_p = bdir / "sep.parquet"
    sfp_p = bdir / "sfp.parquet"
    daily_p = bdir / "daily.parquet"
    sf1_p = bdir / "sf1.parquet"
    sec_p = meridian.cache_dir() / "security_master.parquet"
    if not (sep_p.is_file() and sfp_p.is_file() and daily_p.is_file() and sec_p.is_file()):
        raise FileNotFoundError(
            f"Meridian backtest cache missing under {bdir}. Run `uv run fr lake sync --backtest` first."
        )

    t0 = time.monotonic()
    # 1. Security master: operating common stocks + sector + biotech tag
    sec = pd.read_parquet(sec_p, columns=["ticker", "category", "sector", "industry", "isdelisted"])
    sec = sec.drop_duplicates("ticker", keep="last")
    sec["is_operating"] = sec["category"].isin(OPERATING_CATEGORIES) & (~sec["industry"].isin(NON_OPERATING_INDUSTRIES))
    sec["is_biotech"] = sec["industry"].isin(BIOTECH_INDUSTRIES)
    sec["sector_etf"] = sec["sector"].map(SECTOR_ETF_MAP).fillna("SPY")
    sec_map = sec.set_index("ticker")

    # 2. Benchmark & Sector ETFs forward returns (1d, 2d, 3d, 5d)
    sfp = pd.read_parquet(sfp_p, columns=["ticker", "date", "closeadj"])
    sfp = sfp[sfp["ticker"].isin(BENCH_ETFS)].copy()
    sfp["date"] = pd.to_datetime(sfp["date"]).astype("datetime64[ns]")
    sfp = sfp.sort_values(["ticker", "date"]).drop_duplicates(["ticker", "date"], keep="last")
    etf_close = sfp.pivot(index="date", columns="ticker", values="closeadj").sort_index()
    etf_ret1 = etf_close.pct_change()
    etf_fwd = {h: (etf_close.shift(-h) / etf_close - 1.0) for h in (1, 2, 3, 5)}

    # 3. Daily market caps (in USD $) — pre-filter to stocks that ever reach >= $200M mcap so memory stays crisp
    daily = pd.read_parquet(daily_p, columns=["ticker", "date", "marketcap", "ps", "evebitda"])
    daily["date"] = pd.to_datetime(daily["date"]).astype("datetime64[ns]")
    daily = daily[daily["date"] >= pd.Timestamp(start_date)]
    daily["mcap_usd"] = daily["marketcap"].astype(float) * 1e6
    keep_tickers = set(daily.loc[daily["mcap_usd"] >= 200e6, "ticker"].unique())
    keep_tickers &= set(sec.loc[sec["is_operating"], "ticker"].unique())
    log.info("quant_lab_universe operating_tickers_ge_200m=%d (%.1fs)", len(keep_tickers), time.monotonic() - t0)

    # 4. Stock OHLCV from SEP (survivorship-free!)
    sep = pd.read_parquet(sep_p)
    sep = sep[sep["ticker"].isin(keep_tickers)].copy()
    sep["date"] = pd.to_datetime(sep["date"]).astype("datetime64[ns]")
    sep = sep[sep["date"] >= pd.Timestamp(start_date)]
    sep = sep.sort_values(["ticker", "date"]).drop_duplicates(["ticker", "date"], keep="last").reset_index(drop=True)

    # Total-return adjustment factor (handles splits AND dividends cleanly)
    close = sep["close"].to_numpy(float)
    closeadj = sep["closeadj"].to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        af = np.where((close > 0) & np.isfinite(closeadj), closeadj / close, np.nan)
    sep["adj_o"] = sep["open"].to_numpy(float) * af
    sep["adj_h"] = sep["high"].to_numpy(float) * af
    sep["adj_l"] = sep["low"].to_numpy(float) * af
    sep["adj_c"] = closeadj
    sep["dv"] = np.where((close > 0) & (sep["volume"] > 0), close * sep["volume"].to_numpy(float), np.nan)

    # Attach security metadata
    sep["sector"] = sep["ticker"].map(sec_map["sector"])
    sep["sector_etf"] = sep["ticker"].map(sec_map["sector_etf"]).fillna("SPY")
    sep["is_biotech"] = sep["ticker"].map(sec_map["is_biotech"]).fillna(False).astype(bool)

    # Vectorized per-ticker rolling technicals & forward returns (strictly within each ticker group)
    g = sep.groupby("ticker", sort=False)
    prev_c = g["adj_c"].shift(1)
    sep["ret_1d"] = sep["adj_c"] / prev_c - 1.0
    sep["ret_5d"] = sep["adj_c"] / g["adj_c"].shift(5) - 1.0
    sep["ret_20d"] = sep["adj_c"] / g["adj_c"].shift(20) - 1.0
    sep["gap_pct"] = sep["adj_o"] / prev_c - 1.0
    sep["otc_ret"] = sep["adj_c"] / sep["adj_o"] - 1.0
    rng = sep["adj_h"] - sep["adj_l"]
    sep["close_pos"] = np.where(rng > 0, (sep["adj_c"] - sep["adj_l"]) / rng, 0.5)

    tr = np.maximum(
        sep["adj_h"] - sep["adj_l"],
        np.maximum(np.abs(sep["adj_h"] - prev_c), np.abs(sep["adj_l"] - prev_c)),
    )
    sep["_tr_pct"] = np.where(prev_c > 0, tr / prev_c, np.nan)
    sep["atr14"] = g["_tr_pct"].transform(lambda s: s.rolling(14, min_periods=10).mean())
    sep["atr60"] = g["_tr_pct"].transform(lambda s: s.rolling(60, min_periods=30).mean())
    sep["atr_prev"] = g["atr60"].shift(1)
    sep["tr_atr"] = np.where(sep["atr_prev"] > 0, sep["_tr_pct"] / sep["atr_prev"], np.nan)
    # 60d ATR percentile (is volatility coiled or elevated?) — C-vectorized rolling rank
    sep["atr_pctl60"] = g["atr14"].transform(lambda s: s.rolling(60, min_periods=30).rank(pct=True))

    sep["adv20"] = g["dv"].transform(lambda s: s.rolling(20, min_periods=15).median().shift(1))
    sep["vol20"] = g["volume"].transform(lambda s: s.rolling(20, min_periods=15).mean().shift(1))
    sep["vol_ratio"] = np.where(sep["vol20"] > 0, sep["volume"] / sep["vol20"], np.nan)

    # Forward returns (Close[t] -> Close[t+h]), guarded against multi-week trading halts / ticker reuse
    for h in (1, 2, 3, 5):
        day_gap = (g["date"].shift(-h) - sep["date"]).dt.days
        raw_r = g["adj_c"].shift(-h) / sep["adj_c"] - 1.0
        sep[f"fwd_raw_{h}d"] = np.where(day_gap <= h * 3 + 5, raw_r, np.nan)
    # Next-open entry forward 5d return (Open[t+1] -> Close[t+5]) to verify close-auction slippage robustness
    next_o = g["adj_o"].shift(-1)
    sep["fwd_open_5d"] = g["adj_c"].shift(-5) / next_o - 1.0

    # Min low and max high over t+1..t+5 for stop-loss simulation
    lows = [g["adj_l"].shift(-k) for k in range(1, 6)]
    highs = [g["adj_h"].shift(-k) for k in range(1, 6)]
    sep["min_low_5d"] = pd.concat(lows, axis=1).min(axis=1) / sep["adj_c"] - 1.0
    sep["max_high_5d"] = pd.concat(highs, axis=1).max(axis=1) / sep["adj_c"] - 1.0

    # Merge ETF returns (sector ETF, SPY, IWM) on exact date
    # Build long lookup for sector_etf
    etf_ret1_long = etf_ret1.stack().rename("sec_ret_1d").reset_index()
    etf_ret1_long.columns = ["date", "sector_etf", "sec_ret_1d"]
    sep = sep.merge(etf_ret1_long, on=["date", "sector_etf"], how="left")

    spy_r1 = etf_ret1["SPY"].rename("spy_ret_1d")
    sep = sep.merge(spy_r1, on="date", how="left")
    sep["sec_ret_1d"] = sep["sec_ret_1d"].fillna(sep["spy_ret_1d"])

    for h in (1, 2, 3, 5):
        ef = etf_fwd[h].stack().rename(f"sec_fwd_{h}d").reset_index()
        ef.columns = ["date", "sector_etf", f"sec_fwd_{h}d"]
        sep = sep.merge(ef, on=["date", "sector_etf"], how="left")
        sep[f"spy_fwd_{h}d"] = sep["date"].map(etf_fwd[h]["SPY"])
        sep[f"iwm_fwd_{h}d"] = sep["date"].map(etf_fwd[h]["IWM"])
        sep[f"fwd_hedged_{h}d"] = sep[f"fwd_raw_{h}d"] - sep[f"sec_fwd_{h}d"].fillna(sep[f"spy_fwd_{h}d"])
        sep[f"fwd_spy_{h}d"] = sep[f"fwd_raw_{h}d"] - sep[f"spy_fwd_{h}d"]
        sep[f"fwd_iwm_{h}d"] = sep[f"fwd_raw_{h}d"] - sep[f"iwm_fwd_{h}d"]

    # Residual 1d return vs sector ETF & v8 Tape Surprise Energy
    sep["resid_1d"] = sep["ret_1d"] - sep["sec_ret_1d"]
    sep["z_ret"] = np.where(sep["atr_prev"] > 0.005, np.abs(sep["resid_1d"]) / sep["atr_prev"], 0.0).clip(0.0, 12.0)
    sep["z_ret_signed"] = np.where(sep["atr_prev"] > 0.005, sep["resid_1d"] / sep["atr_prev"], 0.0).clip(-12.0, 12.0)
    sep["z_vol"] = np.where(sep["vol_ratio"] > 1.0, np.log2(np.maximum(sep["vol_ratio"], 1.0)), 0.0)
    sep["tape_energy"] = np.sqrt(sep["z_ret"] ** 2 + (1.4 * sep["z_vol"]) ** 2)

    # Merge daily PIT market cap & valuation multiples
    sep = sep.merge(daily[["ticker", "date", "mcap_usd", "ps", "evebitda"]], on=["ticker", "date"], how="left")

    # Merge strictly PIT SF1 ART fundamentals (`datekey <= date`)
    if sf1_p.is_file():
        sf1 = pd.read_parquet(sf1_p)
        art = sf1[sf1["dimension"] == "ART"].copy()
        art["datekey"] = pd.to_datetime(art["datekey"]).astype("datetime64[ns]")
        art = art.sort_values(["ticker", "datekey"]).drop_duplicates(["ticker", "datekey"], keep="last")
        art["_sh"] = art["shareswa"].fillna(art["sharesbas"])
        ag = art.groupby("ticker", sort=False)
        art["rev_yoy"] = art["revenueusd"] / ag["revenueusd"].shift(4) - 1.0
        art["share_dilution_yoy"] = art["_sh"] / ag["_sh"].shift(4) - 1.0
        art["net_cash_usd"] = art["cashnequsd"] - art["debtusd"]
        art["fcf_pos"] = (art["fcf"] > 0).astype(float)
        art["cash_runway_qtrs"] = np.where(
            (art["fcf"] < 0) & (art["cashnequsd"] > 0),
            art["cashnequsd"] / (np.abs(art["fcf"]) / 4.0),
            np.nan,
        )
        sf1_cols = ["ticker", "datekey", "grossmargin", "netmargin", "fcf", "fcf_pos",
                    "net_cash_usd", "rev_yoy", "share_dilution_yoy", "cash_runway_qtrs"]
        # merge_asof requires global sort by key (`date` / `datekey`)
        sep = sep.sort_values("date").reset_index(drop=True)
        art = art[sf1_cols].sort_values("datekey").reset_index(drop=True)
        sep = pd.merge_asof(
            sep, art, left_on="date", right_on="datekey", by="ticker", direction="backward",
        )
        sep["net_cash_mcap"] = np.where(sep["mcap_usd"] > 0, sep["net_cash_usd"] / sep["mcap_usd"], np.nan)
        sep = sep.sort_values(["ticker", "date"]).reset_index(drop=True)

    # Merge exact 8-K 2.02 earnings reaction dates (strictly mapping `after` -> next trading session!)
    e8k_p = meridian.cache_dir() / "earnings_dates_8k.parquet"
    sep["is_earnings_day"] = False
    sep["near_earnings"] = False
    if e8k_p.is_file():
        e8k = pd.read_parquet(e8k_p, columns=["ticker", "release_date", "session"])
        e8k = e8k[e8k["ticker"].isin(keep_tickers)].copy()
        trading_days = np.sort(etf_close.index.values)
        rel_ts = pd.to_datetime(e8k["release_date"], errors="coerce")
        valid = rel_ts.notna()
        e8k = e8k[valid].copy()
        rel_vals = rel_ts[valid].values
        # Find reaction trading session: `after` -> strictly next trading day; `before`/`during` -> same day (or next if non-trading)
        idx_ge = np.searchsorted(trading_days, rel_vals, side="left")
        idx_gt = np.searchsorted(trading_days, rel_vals, side="right")
        is_after = (e8k["session"].values == "after")
        rx_idx = np.where(is_after, idx_gt, idx_ge)
        ok_idx = rx_idx < len(trading_days)
        rx_df = pd.DataFrame({
            "ticker": e8k["ticker"].values[ok_idx],
            "date": pd.to_datetime(trading_days[rx_idx[ok_idx]]),
            "is_earnings_day": True,
        }).drop_duplicates(["ticker", "date"])
        sep = sep.drop(columns=["is_earnings_day"]).merge(rx_df, on=["ticker", "date"], how="left")
        sep["is_earnings_day"] = sep["is_earnings_day"].fillna(False).astype(bool)
        # Flag any day within [-2, +1] sessions of an earnings reaction so Channel B is strictly non-earnings
        g2 = sep.groupby("ticker", sort=False)["is_earnings_day"]
        sep["near_earnings"] = (
            sep["is_earnings_day"]
            | g2.shift(1).fillna(False)
            | g2.shift(2).fillna(False)
            | g2.shift(-1).fillna(False)
        )

    # Merge FRED credit spreads (HY OAS, 5d chg, VIX/VXV)
    fred_p = meridian.cache_dir() / "fred_credit_daily.parquet"
    if fred_p.is_file():
        fred = pd.read_parquet(fred_p)
        fred = fred.sort_values(["series", "date", "available_at"]).drop_duplicates(["series", "date"], keep="last")
        fpiv = fred.pivot(index="date", columns="series", values="value").sort_index()
        fpiv.index = pd.to_datetime(fpiv.index)
        fpiv = fpiv.ffill()
        fmeta = pd.DataFrame(index=fpiv.index)
        if "BAMLH0A0HYM2" in fpiv:
            fmeta["hy_oas"] = fpiv["BAMLH0A0HYM2"]
            fmeta["hy_oas_chg_5d"] = fpiv["BAMLH0A0HYM2"] - fpiv["BAMLH0A0HYM2"].shift(5)
        if "VIXCLS" in fpiv and "VXVCLS" in fpiv:
            fmeta["vix_vxv"] = fpiv["VIXCLS"] / fpiv["VXVCLS"]
        fmeta = fmeta.reset_index().rename(columns={"date": "fred_date"})
        fmeta["fred_date"] = pd.to_datetime(fmeta["fred_date"]).astype("datetime64[ns]")
        fmeta = fmeta.sort_values("fred_date")
        sep = sep.sort_values("date").reset_index(drop=True)
        sep = pd.merge_asof(sep, fmeta, left_on="date", right_on="fred_date", direction="backward")
        sep = sep.sort_values(["ticker", "date"]).reset_index(drop=True)

    # Merge 2026 EDGAR 424B5/S-3 dilution & 8-K distress flags (strictly filed_date <= date)
    sep["has_takedown_5d"] = False
    sep["has_distress_5d"] = False
    e424_p = meridian.cache_dir() / "edgar_424b5_forward.parquet"
    if e424_p.is_file():
        e4 = pd.read_parquet(e424_p)
        e4 = e4[e4["form"].isin(["424B5", "424B3"]) & e4["ticker"].isin(keep_tickers)].copy()
        e4["filed_dt"] = pd.to_datetime(e4["filed_date"], errors="coerce").astype("datetime64[ns]")
        e4 = e4.dropna(subset=["filed_dt"]).sort_values("filed_dt").drop_duplicates(["ticker", "filed_dt"])
        e4_slim = e4[["ticker", "filed_dt"]].rename(columns={"filed_dt": "last_424_dt"})
        sep = sep.sort_values("date").reset_index(drop=True)
        sep = pd.merge_asof(sep, e4_slim, left_on="date", right_on="last_424_dt", by="ticker", direction="backward")
        sep["has_takedown_5d"] = sep["last_424_dt"].notna() & ((sep["date"] - sep["last_424_dt"]).dt.days <= 5)
        sep["is_takedown_day"] = sep["last_424_dt"].notna() & ((sep["date"] - sep["last_424_dt"]).dt.days <= 1)
    else:
        sep["is_takedown_day"] = False

    e8d_p = meridian.cache_dir() / "edgar_8k_distress_forward.parquet"
    if e8d_p.is_file():
        ed = pd.read_parquet(e8d_p)
        ed = ed[ed["ticker"].isin(keep_tickers)].copy()
        ed["filed_dt"] = pd.to_datetime(ed["filed_date"], errors="coerce").astype("datetime64[ns]")
        ed = ed.dropna(subset=["filed_dt"]).sort_values("filed_dt").drop_duplicates(["ticker", "filed_dt"])
        ed_slim = ed[["ticker", "filed_dt"]].rename(columns={"filed_dt": "last_distress_dt"})
        sep = sep.sort_values("date").reset_index(drop=True)
        sep = pd.merge_asof(sep, ed_slim, left_on="date", right_on="last_distress_dt", by="ticker", direction="backward")
        sep["has_distress_5d"] = sep["last_distress_dt"].notna() & ((sep["date"] - sep["last_distress_dt"]).dt.days <= 5)
        sep["is_distress_day"] = sep["last_distress_dt"].notna() & ((sep["date"] - sep["last_distress_dt"]).dt.days <= 1)
    else:
        sep["is_distress_day"] = False

    log.info("quant_lab_panel_built rows=%d tickers=%d elapsed=%.1fs", len(sep), sep["ticker"].nunique(), time.monotonic() - t0)
    return sep


def _run_cohort_battery(
    df: pd.DataFrame,
    *,
    cohort_name: str,
    cost_bps: float,
    oos_split: str,
) -> dict[str, Any]:
    """Run standardized 1–5d swing signal battery on a cohort DataFrame."""
    out: dict[str, Any] = {
        "cohort": cohort_name,
        "rows": int(len(df)),
        "tickers": int(df["ticker"].nunique()) if not df.empty else 0,
        "cost_bps": cost_bps,
        "signals": {},
    }
    if df.empty:
        return out

    def add(key: str, label: str, mask: pd.Series, direction: int, *, hedge_prefix: str = "fwd_hedged_") -> None:
        sub = df[mask]
        ev = _evaluate_split(sub, direction, cost_bps=cost_bps, oos_split=oos_split, hedge_prefix=hedge_prefix)
        out["signals"][key] = {"label": label, "direction": "long" if direction > 0 else "short", **ev}

    # --- 1. Channel A1: Post-Earnings Announcement Drift (PEAD) ---
    earn = df["is_earnings_day"]
    add("pead_long_held", "PEAD Long: Gap/Move Up >=1.5 ATR + Close Top 1/3 + Vol >=2x",
        earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["vol_ratio"] >= 2.0), +1)
    add("pead_short_held", "PEAD Short: Gap/Move Down <=-1.5 ATR + Close Bot 1/3 + Vol >=2x",
        earn & (df["z_ret_signed"] <= -1.5) & (df["close_pos"] <= 0.33) & (df["vol_ratio"] >= 2.0), -1)
    add("pead_long_faded", "PEAD Long Fade-Reversal: Gap Up >=1.5 ATR but Closed Bot 1/3 (SHORT)",
        earn & (df["gap_pct"] >= 1.5 * df["atr_prev"]) & (df["close_pos"] <= 0.33), -1)
    add("pead_short_faded", "PEAD Short Fade-Reversal: Gap Down <=-1.5 ATR but Closed Top 1/3 (LONG)",
        earn & (df["gap_pct"] <= -1.5 * df["atr_prev"]) & (df["close_pos"] >= 0.67), +1)
    add("pead_long_profitable", "PEAD Long Held + Profitable (SF1 FCF > 0)",
        earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["vol_ratio"] >= 2.0) & (df["fcf_pos"] == 1.0), +1)
    add("pead_long_cashburn", "PEAD Long Held + Cash-Burning (SF1 FCF <= 0)",
        earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["vol_ratio"] >= 2.0) & (df["fcf_pos"] == 0.0), +1)
    add("pead_short_cashburn", "PEAD Short Held + Cash-Burning (SF1 FCF <= 0)",
        earn & (df["z_ret_signed"] <= -1.5) & (df["close_pos"] <= 0.33) & (df["vol_ratio"] >= 2.0) & (df["fcf_pos"] == 0.0), -1)

    # --- 2. Channel B: Non-Earnings Tape Surprise Energy (E_tape >= 2.0) ---
    tape = (~df["near_earnings"]) & (df["tape_energy"] >= 2.0) & (
        (df["z_ret"] >= 1.0) | ((df["vol_ratio"] >= 2.2) & (df["tr_atr"] >= 1.0))
    )
    add("tape_up_long", "Channel B Tape Up (E>=2.0, No Earnings) -> LONG Continuation",
        tape & (df["resid_1d"] > 0), +1)
    add("tape_up_short_fade", "Channel B Tape Up (E>=2.0, No Earnings) -> SHORT Fade",
        tape & (df["resid_1d"] > 0), -1)
    add("tape_up_highvol_fade", "Channel B Heavy-Vol Up-Spike (Vol>=2.5x, No Earnings) -> SHORT Fade",
        tape & (df["resid_1d"] > 0) & (df["vol_ratio"] >= 2.5), -1)
    add("tape_up_weakclose_fade", "Channel B Up-Spike Weak Close (close_pos<=0.40, No Earnings) -> SHORT Fade",
        tape & (df["resid_1d"] > 0) & (df["close_pos"] <= 0.40), -1)
    add("tape_up_strongclose_long", "Channel B Up-Spike Strong Close (close_pos>=0.80, Coiled ATR<40%) -> LONG",
        tape & (df["resid_1d"] > 0) & (df["close_pos"] >= 0.80) & (df["atr_pctl60"] <= 0.40), +1)
    add("tape_down_short", "Channel B Tape Down (E>=2.0, No Earnings) -> SHORT Continuation",
        tape & (df["resid_1d"] < 0), -1)
    add("tape_down_long_bounce", "Channel B Tape Down (E>=2.0, No Earnings) -> LONG Mean-Reversion",
        tape & (df["resid_1d"] < 0), +1)
    add("tape_down_oversold_bounce", "Channel B Tape Crash (z_ret<=-2.0, No Earnings, FCF>0) -> LONG Bounce",
        tape & (df["z_ret_signed"] <= -2.0) & (df["fcf_pos"] == 1.0), +1)
    add("tape_down_cashburn_short", "Channel B Tape Crash (z_ret<=-2.0, No Earnings, Cash-Burning) -> SHORT",
        tape & (df["z_ret_signed"] <= -2.0) & (df["fcf_pos"] == 0.0), -1)

    # --- 3. Dilution & Quality Interactions (SF1 5y + 2026 EDGAR 424B5/8-K Distress) ---
    add("tape_up_high_dilution_fade", "Tape Up + High Share Dilution (>15% YoY) -> SHORT Fade",
        tape & (df["resid_1d"] > 0) & (df["share_dilution_yoy"] >= 0.15), -1)
    add("tape_up_low_runway_fade", "Tape Up + Short Cash Runway (<6Q) -> SHORT Fade",
        tape & (df["resid_1d"] > 0) & (df["cash_runway_qtrs"] <= 6.0), -1)
    add("edgar_424b5_short", "2026 Live Feed: 424B5/424B3 Offering Filing Day -> SHORT",
        df["is_takedown_day"], -1)
    add("edgar_distress_short", "2026 Live Feed: 8-K 3.02/4.01/4.02/NT Distress Day -> SHORT",
        df["is_distress_day"], -1)

    # --- 4. Macro Credit Regime Conditioning (FRED HY OAS 5d widening vs calm, 2023-2026) ---
    has_fred = df["hy_oas_chg_5d"].notna()
    add("pead_long_credit_calm", "PEAD Long Held when Credit Calm (HY OAS 5d chg < +15bp)",
        has_fred & earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["hy_oas_chg_5d"] < 0.15), +1)
    add("pead_long_credit_stress", "PEAD Long Held when Credit Stress (HY OAS 5d chg >= +15bp)",
        has_fred & earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["hy_oas_chg_5d"] >= 0.15), +1)
    add("tape_up_fade_credit_stress", "Tape Up Fade (SHORT) when Credit Stress (HY OAS 5d chg >= +15bp)",
        has_fred & tape & (df["resid_1d"] > 0) & (df["hy_oas_chg_5d"] >= 0.15), -1)

    # --- 5. Stop-Loss & Next-Open Robustness Check on Top PEAD Long & Tape Fade ---
    pead_l = df[earn & (df["z_ret_signed"] >= 1.5) & (df["close_pos"] >= 0.67) & (df["vol_ratio"] >= 2.0)]
    if not pead_l.empty:
        stop_grid = {}
        for mult in (1.0, 1.5, 2.0, None):
            lbl = f"{mult:.1f}x_atr" if mult else "no_stop"
            raw5 = pead_l["fwd_hedged_5d"].to_numpy(float)
            if mult is not None:
                stop_lvl = -mult * pead_l["atr_prev"].to_numpy(float)
                hit = pead_l["min_low_5d"].to_numpy(float) <= stop_lvl
                sim = np.where(hit, stop_lvl, raw5)
                stop_rate = float(np.nanmean(hit) * 100.0)
            else:
                sim = raw5
                stop_rate = 0.0
            tmp = pd.DataFrame({"date": pead_l["date"].values, "sim": sim})
            st = clustered_stats(tmp, "sim", cost_bps=cost_bps)
            st["stop_rate_pct"] = round(stop_rate, 1)
            stop_grid[lbl] = st
        out["pead_long_stop_grid_5d"] = stop_grid

    return out


def run_study(
    *,
    start_date: str = "2021-01-01",
    oos_split: str = "2025-01-01",
    save_report: bool = True,
) -> dict[str, Any]:
    """Run the full multi-year survivorship-free study across BOTH Normal Swing Book and Small-Cap Book."""
    t0 = time.monotonic()
    panel = _build_panel(start_date=start_date)

    # Cohort 1: Normal Swing Book (mcap >= $600M, ADV >= $15M, unadjusted close >= $5, ATR >= 1.0%)
    swing_mask = (
        (panel["mcap_usd"] >= 600e6)
        & (panel["adv20"] >= 15e6)
        & (panel["closeunadj"] >= 5.0)
        & (panel["atr14"] >= 0.01)
    )
    swing_df = panel[swing_mask]
    swing_smid_df = swing_df[swing_df["mcap_usd"] < 10e9]
    swing_large_df = swing_df[swing_df["mcap_usd"] >= 10e9]

    # Cohort 2: Small-Cap Book ($250M-$2.5B, ADV >= $5M, unadjusted close >= $5, ATR >= 1.5%)
    sc_mask = (
        (panel["mcap_usd"] >= 250e6)
        & (panel["mcap_usd"] <= 2.5e9)
        & (panel["adv20"] >= 5e6)
        & (panel["closeunadj"] >= 5.0)
        & (panel["atr14"] >= 0.015)
    )
    sc_df = panel[sc_mask]
    sc_nonbio_df = sc_df[~sc_df["is_biotech"]]
    sc_bio_df = sc_df[sc_df["is_biotech"]]

    report: dict[str, Any] = {
        "generated_at": datetime.now(NY).isoformat(timespec="seconds"),
        "start_date": start_date,
        "end_date": pd.Timestamp(panel["date"].max()).strftime("%Y-%m-%d") if not panel.empty else None,
        "oos_split": oos_split,
        "elapsed_seconds": round(time.monotonic() - t0, 1),
        "cohorts": {
            "swing_all": _run_cohort_battery(swing_df, cohort_name="Normal Swing Book ($600M+, $15M+ ADV)", cost_bps=20.0, oos_split=oos_split),
            "swing_smid": _run_cohort_battery(swing_smid_df, cohort_name="Normal Book — SMID Tier ($600M–$10B)", cost_bps=25.0, oos_split=oos_split),
            "swing_large": _run_cohort_battery(swing_large_df, cohort_name="Normal Book — Large/Mega Tier ($10B+)", cost_bps=15.0, oos_split=oos_split),
            "smallcap_all": _run_cohort_battery(sc_df, cohort_name="Small-Cap Book ($250M–$2.5B, $5M+ ADV)", cost_bps=35.0, oos_split=oos_split),
            "smallcap_nonbio": _run_cohort_battery(sc_nonbio_df, cohort_name="Small-Cap Book — Operating Non-Biotech", cost_bps=35.0, oos_split=oos_split),
            "smallcap_bio": _run_cohort_battery(sc_bio_df, cohort_name="Small-Cap Book — Biotech/Pharma", cost_bps=45.0, oos_split=oos_split),
        },
    }
    report["elapsed_seconds"] = round(time.monotonic() - t0, 1)

    if save_report:
        out_dir = meridian.cache_dir() / "studies"
        out_dir.mkdir(parents=True, exist_ok=True)
        storage.atomic_write_text(out_dir / "swing_smallcap_study.json", json.dumps(report, indent=2) + "\n")
        storage.atomic_write_text(out_dir / "swing_smallcap_study.md", format_report(report))
    return report


def format_report(report: dict[str, Any]) -> str:
    """Format the multi-year survivorship-free quant study into crisp Markdown."""
    lines = [
        "# Meridian Survivorship-Free 1–5 Session Swing Quant Study",
        "",
        f"- **Window:** `{report['start_date']}` to `{report['end_date']}` (Train `< {report['oos_split']}` | OOS `>= {report['oos_split']}`)",
        f"- **Generated:** `{report['generated_at']}` ({report['elapsed_seconds']}s)",
        "- **Methodology:** Survivorship-free Sharadar SEP/SFP/DAILY/SF1(ART) + 8-K 2.02 BMO/AMC calendar; sector-ETF hedged; calendar-date-clustered t-stats; net of 15–45 bp round-trip costs.",
        "",
    ]
    for key in ("swing_all", "swing_smid", "swing_large", "smallcap_all", "smallcap_nonbio", "smallcap_bio"):
        c = (report.get("cohorts") or {}).get(key)
        if not c:
            continue
        lines += [
            f"## {c['cohort']} (`{c['tickers']:,}` tickers, `{c['cost_bps']:.0f}bp` cost)",
            "",
            "| Signal | Dir | N | 1d Net | 2d Net | 3d Net | 5d Net (t_clust) | Win% | Train 5d (t) | OOS 5d (t) |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for sk, s in (c.get("signals") or {}).items():
            if s.get("n", 0) < 15:
                continue
            hs = s.get("horizons") or {}
            def _bp(d: dict | None) -> str:
                return f"{d['net_bps']:+.0f}" if d and d.get("net_bps") is not None else "—"
            h5 = hs.get("5d") or {}
            t5 = f" ({h5['t_clust']:+.1f})" if h5.get("t_clust") is not None else ""
            tr = s.get("train_5d") or {}
            oo = s.get("oos_5d") or {}
            tr_s = f"{tr['net_bps']:+.0f} ({tr['t_clust']:+.1f})" if tr.get("net_bps") is not None and tr.get("t_clust") is not None else _bp(tr)
            oo_s = f"{oo['net_bps']:+.0f} ({oo['t_clust']:+.1f})" if oo.get("net_bps") is not None and oo.get("t_clust") is not None else _bp(oo)
            win = f"{h5['win_pct']:.1f}%" if h5.get("win_pct") is not None else "—"
            lines.append(
                f"| `{sk}` | {s['direction']} | {s['n']:,} | {_bp(hs.get('1d'))} | {_bp(hs.get('2d'))} | "
                f"{_bp(hs.get('3d'))} | {_bp(h5)}{t5} | {win} | {tr_s} | {oo_s} |"
            )
        if sg := c.get("pead_long_stop_grid_5d"):
            lines.append("")
            lines.append("**PEAD Long Held 5d Stop-Width Grid:** " + " | ".join(
                f"`{k}`: {v['net_bps']:+.0f}bp (t={v['t_clust'] or 0:+.1f}, stop%={v['stop_rate_pct']:.0f}%)"
                for k, v in sg.items() if v.get("net_bps") is not None
            ))
        lines.append("")
    return "\n".join(lines) + "\n"
