"""Point-in-time options IV, term structure, skew, and unusual-activity archiver (`fr paper options`).

Archives strictly pre-outcome, per-pass options-chain snapshots under `journal/paper/options/<session>-<slot>.json`
(with a daily rollup at `journal/paper/options/<session>.json` for backward compatibility) so options-implied
expectations accumulate cleanly into replayable history without stale cross-pass reuse:
  - `iv_30d`: nearest 14–50 DTE ATM implied volatility (annualized)
  - `iv_front`, `front_dte`, `term_slope`: nearest 4–18 DTE front-month IV & `iv_front / iv_30d` (>1.15 backwardation)
  - `rv_20d`: 20-day realized volatility from daily bars
  - `iv_rv_ratio`: `iv_30d / rv_20d` (>1.3 = event already priced; <0.9 = options asleep)
  - `implied_5d_move_pct`, `front_5d_move_pct`: 1-sigma expected 5-session move (`iv * sqrt(5/252) * 100`)
  - `put_call_skew`: ~5% OTM put IV minus ~5% OTM call IV (crash fear vs call-chase skew)
  - `atm_spread_pct`: ATM option bid-ask spread as % of midpoint (options liquidity quality check)
  - `call_vol`, `put_vol`, `put_call_vol_ratio`, `total_opt_vol`, `total_oi`, `vol_oi_ratio`, `front_opt_vol`, `all_opt_vol`

Live passes never read `journal/paper/options/` (blocked in `passes.DISALLOWED`). Replay can inject it
with `--options`, and `screen_v7.py` uses it for the `unusual_options` door once archived.
"""

from __future__ import annotations

import json
import logging
import math
import time as clock
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .. import bars, storage
from ..config import NY
from ..universe import ETFS
from . import proposals

log = logging.getLogger(__name__)

PAUSE = 0.35  # gentle pacing for Yahoo Finance options endpoint


def path(session: date | str, slot: str | None = None) -> Path:
    s = session.isoformat() if isinstance(session, date) else str(session)
    name = f"{s}-{slot}.json" if slot else f"{s}.json"
    return proposals.root() / "options" / name


def load(session: date | str, slot: str | None = None) -> dict | None:
    if slot:
        p_slot = path(session, slot)
        if p_slot.exists():
            try:
                return json.loads(p_slot.read_text())
            except (OSError, ValueError):
                pass
    p = path(session)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _num(v, digits: int = 4) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, digits) if math.isfinite(f) else None


def _rv20(symbol: str, as_of: date) -> tuple[float | None, float | None]:
    """(last_close, 20d annualized realized volatility) strictly <= as_of from local daily bars."""
    p = Path("data/bars_daily") / f"symbol={symbol.replace(' ', '_')}.parquet"
    if not p.exists():
        return None, None
    try:
        df = pd.read_parquet(p, columns=["date", "close"])
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df[df["date"] <= as_of].sort_values("date").drop_duplicates("date")
        if len(df) < 22:
            return None, None
        c = df["close"].to_numpy(float)
        if c[-1] <= 0:
            return None, None
        rets = np.diff(np.log(c[-22:]))
        rv = float(np.std(rets, ddof=1) * math.sqrt(252.0))
        return float(c[-1]), rv if math.isfinite(rv) and rv > 0 else None
    except Exception:  # noqa: BLE001
        return None, None


def _pick_expiry(expiries: list[str], as_of: date) -> tuple[str | None, int | None]:
    """Pick the options expiry closest to 30 DTE (preferring 14..50 DTE)."""
    parsed = []
    for e in expiries or []:
        try:
            d = date.fromisoformat(str(e)[:10])
            dte = (d - as_of).days
            if dte >= 5:
                parsed.append((dte, str(e)))
        except ValueError:
            continue
    if not parsed:
        return None, None
    in_band = [x for x in parsed if 14 <= x[0] <= 50]
    pool = in_band or parsed
    dte, exp = min(pool, key=lambda x: abs(x[0] - 30))
    return exp, dte


def _pick_front_expiry(expiries: list[str], as_of: date, main_exp: str | None) -> tuple[str | None, int | None]:
    """Pick a distinct near-term front expiry (4..18 DTE, preferring 5..14 DTE) for term-structure slope."""
    parsed = []
    for e in expiries or []:
        s = str(e)
        if main_exp and s == main_exp:
            continue
        try:
            d = date.fromisoformat(s[:10])
            dte = (d - as_of).days
            if 4 <= dte <= 18:
                parsed.append((dte, s))
        except ValueError:
            continue
    if not parsed:
        return None, None
    in_band = [x for x in parsed if 5 <= x[0] <= 14]
    pool = in_band or parsed
    dte, exp = min(pool, key=lambda x: abs(x[0] - 9))
    return exp, dte


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_price(spot: float, strike: float, t: float, sigma: float, is_call: bool, r: float = 0.045) -> float:
    if t <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return max(0.0, (spot - strike) if is_call else (strike - spot))
    st = sigma * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t) / st
    d2 = d1 - st
    disc = math.exp(-r * t)
    if is_call:
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _bs_iv(price: float, spot: float, strike: float, dte: int, is_call: bool) -> float | None:
    """Solve annualized Black-Scholes IV from option price when Yahoo zeroes out impliedVolatility overnight."""
    if price <= 0 or spot <= 0 or strike <= 0 or dte <= 0:
        return None
    intrinsic = max(0.0, (spot - strike) if is_call else (strike - spot))
    if price <= intrinsic + 1e-4:
        return None
    t = dte / 365.0
    lo, hi = 0.03, 4.0
    if _bs_price(spot, strike, t, lo, is_call) > price or _bs_price(spot, strike, t, hi, is_call) < price:
        return None
    for _ in range(36):
        mid = 0.5 * (lo + hi)
        if _bs_price(spot, strike, t, mid, is_call) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def summarize_chain(calls: pd.DataFrame, puts: pd.DataFrame, spot: float, *,
                    rv20: float | None = None, expiry: str | None = None, dte: int | None = None) -> dict:
    """Compute compact, point-in-time options IV, skew, and volume/OI metrics from one expiry's chain."""
    if spot <= 0:
        return {}

    def _clean(df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty or "strike" not in df.columns:
            return pd.DataFrame()
        out = df.copy()
        for col in ("strike", "impliedVolatility", "bid", "ask", "lastPrice"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce")
        for col in ("volume", "openInterest"):
            out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0.0) if col in out.columns else 0.0
        return out.dropna(subset=["strike"])

    cdf, pdf = _clean(calls), _clean(puts)
    if cdf.empty and pdf.empty:
        return {}

    def _iv_near(df: pd.DataFrame, target_strike: float, is_call: bool) -> float | None:
        if df.empty:
            return None
        band = df[(df["strike"] - target_strike).abs() <= spot * 0.06]
        if band.empty:
            return None
        # Prefer live bid/ask quoted Yahoo IV (>= 5% annualized) INSIDE the target strike band;
        # otherwise fall back to Black-Scholes IV solved from lastPrice (for overnight chains where bid/ask == 0).
        if "bid" in band.columns and "ask" in band.columns and "impliedVolatility" in band.columns:
            valid = band[
                (band["bid"] > 0) & (band["ask"] > 0)
                & (band["impliedVolatility"] >= 0.05) & (band["impliedVolatility"] < 5.0)
            ]
            if not valid.empty:
                idx = (valid["strike"] - target_strike).abs().idxmin()
                return float(valid.loc[idx, "impliedVolatility"])
        if "impliedVolatility" in band.columns and "lastPrice" not in band.columns:
            valid = band[(band["impliedVolatility"] >= 0.05) & (band["impliedVolatility"] < 5.0)]
            if not valid.empty:
                idx = (valid["strike"] - target_strike).abs().idxmin()
                return float(valid.loc[idx, "impliedVolatility"])
        if "lastPrice" in band.columns and dte and dte > 0:
            near = band[band["lastPrice"] > 0].copy()
            if not near.empty:
                near["_dist"] = (near["strike"] - target_strike).abs()
                near["_novol"] = (near["volume"] <= 0).astype(int)
                for _, row in near.sort_values(["_novol", "_dist"]).head(5).iterrows():
                    iv = _bs_iv(float(row["lastPrice"]), spot, float(row["strike"]), dte, is_call)
                    if iv is not None:
                        return iv
        return None

    atm_c = _iv_near(cdf, spot, True)
    atm_p = _iv_near(pdf, spot, False)
    atm_vals = [v for v in (atm_c, atm_p) if v is not None]
    iv_30d = float(np.mean(atm_vals)) if atm_vals else None

    def _atm_spread(df: pd.DataFrame) -> float | None:
        if df.empty or "bid" not in df.columns or "ask" not in df.columns:
            return None
        band = df[((df["strike"] - spot).abs() <= spot * 0.06) & (df["bid"] > 0) & (df["ask"] > 0)]
        if band.empty:
            return None
        idx = (band["strike"] - spot).abs().idxmin()
        b, a = float(band.loc[idx, "bid"]), float(band.loc[idx, "ask"])
        mid = 0.5 * (b + a)
        return ((a - b) / mid * 100.0) if mid > 0 and a >= b else None

    spr_vals = [v for v in (_atm_spread(cdf), _atm_spread(pdf)) if v is not None]
    atm_spread_pct = float(np.mean(spr_vals)) if spr_vals else None

    otm_p = _iv_near(pdf, spot * 0.95, False)
    otm_c = _iv_near(cdf, spot * 1.05, True)
    skew = (otm_p - otm_c) if (otm_p is not None and otm_c is not None) else None

    call_vol = float(cdf["volume"].sum()) if not cdf.empty else 0.0
    put_vol = float(pdf["volume"].sum()) if not pdf.empty else 0.0
    total_vol = call_vol + put_vol
    total_oi = (float(cdf["openInterest"].sum()) if not cdf.empty else 0.0) + (
        float(pdf["openInterest"].sum()) if not pdf.empty else 0.0
    )
    # Yahoo sometimes zeroes OI overnight; only compute vol/OI when OI is genuinely populated (>= 100)
    vol_oi = _num(total_vol / total_oi, 3) if total_oi >= 100 else None

    facts: dict[str, object] = {
        "expiry": expiry,
        "dte": dte,
        "spot": _num(spot, 2),
        "iv_30d": _num(iv_30d, 4),
        "rv_20d": _num(rv20, 4),
        "iv_rv_ratio": _num(iv_30d / rv20, 3) if (iv_30d and rv20 and rv20 > 0) else None,
        "implied_5d_move_pct": _num(iv_30d * math.sqrt(5.0 / 252.0) * 100.0, 2) if iv_30d else None,
        "put_call_skew": _num(skew, 4),
        "atm_spread_pct": _num(atm_spread_pct, 2),
        "call_vol": int(round(call_vol)),
        "put_vol": int(round(put_vol)),
        "total_opt_vol": int(round(total_vol)),
        "total_oi": int(round(total_oi)) if total_oi >= 100 else None,
        "put_call_vol_ratio": _num(put_vol / call_vol, 3) if call_vol > 0 else None,
        "vol_oi_ratio": vol_oi,
    }
    return {k: v for k, v in facts.items() if v is not None}


def pull(symbol: str, as_of: date | None = None, *, ticker_factory=None) -> dict:
    """Fetch a point-in-time options snapshot (30d + front-month term structure) for one symbol via Yahoo Finance."""
    import yfinance as yf

    day = as_of or datetime.now(NY).date()
    bar_close, rv20 = _rv20(symbol, day)
    t = (ticker_factory or yf.Ticker)(bars._ticker(symbol))
    errors: list[str] = []
    facts: dict = {}
    try:
        # Always prefer live spot price from fast_info over settled daily close so ATM/skew/BS-IV are centered on live tape.
        spot: float | None = None
        try:
            info = t.fast_info or {}
            live_px = float(info.get("lastPrice") or info.get("previousClose") or 0)
            if math.isfinite(live_px) and live_px > 0:
                spot = live_px
        except Exception:  # noqa: BLE001
            spot = None
        if spot is None:
            spot = bar_close

        expiries = list(t.options or [])
        exp, dte = _pick_expiry(expiries, day)
        if not exp:
            errors.append("no_expiries")
        elif not spot:
            errors.append("no_spot_price")
        else:
            chain = t.option_chain(exp)
            facts = summarize_chain(chain.calls, chain.puts, spot, rv20=rv20, expiry=exp, dte=dte)
            # Also pull near-term front expiry (4..18 DTE) when available for term-structure slope & weekly flow.
            f_exp, f_dte = _pick_front_expiry(expiries, day, exp)
            if f_exp and f_dte:
                try:
                    f_chain = t.option_chain(f_exp)
                    ff = summarize_chain(f_chain.calls, f_chain.puts, spot, rv20=rv20, expiry=f_exp, dte=f_dte)
                    iv_front = ff.get("iv_30d")
                    iv_main = facts.get("iv_30d")
                    facts["front_expiry"] = f_exp
                    facts["front_dte"] = f_dte
                    if iv_front is not None:
                        facts["iv_front"] = iv_front
                        facts["front_5d_move_pct"] = _num(float(iv_front) * math.sqrt(5.0 / 252.0) * 100.0, 2)
                        if iv_main and float(iv_main) > 0:
                            facts["term_slope"] = _num(float(iv_front) / float(iv_main), 3)
                    f_vol = int(ff.get("total_opt_vol") or 0)
                    facts["front_opt_vol"] = f_vol
                    if ff.get("total_oi") is not None:
                        facts["front_oi"] = ff["total_oi"]
                    if ff.get("vol_oi_ratio") is not None:
                        facts["front_vol_oi_ratio"] = ff["vol_oi_ratio"]
                    facts["all_opt_vol"] = int(facts.get("total_opt_vol") or 0) + f_vol
                except Exception as fe:  # noqa: BLE001
                    errors.append(f"front:{type(fe).__name__}:{fe}"[:120])
    except Exception as e:  # noqa: BLE001
        errors.append(f"{type(e).__name__}: {e}"[:160])
    return {
        "symbol": symbol,
        "pulled_at": datetime.now(NY).isoformat(timespec="seconds"),
        "facts": {k: v for k, v in facts.items() if v is not None},
        **({"errors": errors} if errors else {}),
    }


def session_symbols(session: date, slot: str | None = None) -> list[str]:
    """Every stock/ETF appearing in the session's (or slot's) live screens (`candidates`, `more`, `in_book`) or proposals."""
    from .. import journal

    syms: set[str] = set()
    s_str = session.isoformat()
    sc_dir = journal.JOURNAL / "screens" / "live"
    if sc_dir.exists():
        paths = [sc_dir / f"{s_str}-{slot}.json"] if slot else sorted(sc_dir.glob(f"{s_str}-*.json"))
        for p in paths:
            if not p.exists():
                continue
            try:
                doc = json.loads(p.read_text())
                for bucket in ("candidates", "more", "held_back"):
                    for c in doc.get(bucket) or []:
                        if not isinstance(c, dict):
                            continue
                        if c.get("kind") in ("stock", "etf") and c.get("name"):
                            syms.add(c["name"])
                        for m in c.get("members") or []:
                            syms.add(m)
                for h in doc.get("in_book") or []:
                    if isinstance(h, dict) and h.get("kind") in ("stock", "etf") and h.get("name"):
                        syms.add(h["name"])
            except (OSError, ValueError):
                pass
    p_file = proposals.root() / "proposals" / f"{s_str}.json"
    if p_file.exists():
        try:
            doc = json.loads(p_file.read_text())
            for p in doc.get("proposals") or []:
                if slot and p.get("pass") != slot:
                    continue
                for leg in (*(p.get("long") or []), *(p.get("short") or [])):
                    if leg not in ETFS:
                        syms.add(leg)
        except (OSError, ValueError):
            pass
    return sorted(syms)


def record(session: date | None = None, *, slot: str | None = None, symbols: list[str] | None = None,
           pause: float = PAUSE, ticker_factory=None, force: bool = False) -> dict:
    """Archive point-in-time options IV/term-structure/skew/flow facts for `session` (or `session`-`slot`).

    When `slot` is given, writes a dedicated per-pass snapshot to `journal/paper/options/<session>-<slot>.json`
    so repeat symbols across night/morning/midday always get fresh pass-time IV & flow (never stale earlier-pass
    data), and also backfills any missing symbols into the daily rollup `journal/paper/options/<session>.json`.
    """
    day = session or datetime.now(NY).date()
    want = sorted(set(symbols)) if symbols is not None else session_symbols(day, slot=slot)
    dest = path(day, slot=slot)
    existing: dict = {}
    if dest.exists():
        try:
            existing = json.loads(dest.read_text())
        except (OSError, ValueError):
            existing = {}
    sym_map: dict[str, dict] = dict(existing.get("symbols") or {})

    pulled = 0
    failed = 0
    for sym in want:
        if not force and sym in sym_map and (sym_map[sym].get("facts") or {}).get("iv_30d") is not None:
            continue
        res = pull(sym, day, ticker_factory=ticker_factory)
        sym_map[sym] = res
        if res.get("facts"):
            pulled += 1
        else:
            failed += 1
        if pause > 0:
            clock.sleep(pause)

    now_iso = datetime.now(NY).isoformat(timespec="seconds")
    doc = {
        "session": day.isoformat(),
        **({"pass": slot} if slot else {}),
        "updated_at": now_iso,
        "count": len(sym_map),
        "symbols": sym_map,
    }
    storage.atomic_write_text(dest, json.dumps(doc, indent=1) + "\n")

    # Also keep the daily rollup populated with any new symbols for legacy callers (`options.load(day)` without slot)
    if slot:
        daily_dest = path(day)
        daily_existing: dict = {}
        if daily_dest.exists():
            try:
                daily_existing = json.loads(daily_dest.read_text())
            except (OSError, ValueError):
                daily_existing = {}
        daily_syms: dict[str, dict] = dict(daily_existing.get("symbols") or {})
        for sym, rec in sym_map.items():
            if sym not in daily_syms or (daily_syms[sym].get("facts") or {}).get("iv_30d") is None:
                daily_syms[sym] = rec
        daily_doc = {
            "session": day.isoformat(),
            "updated_at": now_iso,
            "count": len(daily_syms),
            "symbols": daily_syms,
        }
        storage.atomic_write_text(daily_dest, json.dumps(daily_doc, indent=1) + "\n")

    return {
        "session": day.isoformat(),
        **({"pass": slot} if slot else {}),
        "path": str(dest),
        "requested": len(want),
        "pulled": pulled,
        "failed": failed,
        "total_archived": len(sym_map),
    }


def format_options_line(facts: dict) -> str:
    """Format 1 compact point-in-time options line for replay / judge dossiers."""
    if not facts:
        return ""
    bits = []
    if facts.get("iv_30d") is not None:
        s = f"30d IV {float(facts['iv_30d']) * 100:.0f}%"
        if facts.get("iv_rv_ratio") is not None:
            ratio = float(facts["iv_rv_ratio"])
            tag = " (elevated)" if ratio >= 1.3 else (" (cheap)" if ratio <= 0.9 else "")
            s += f" ({ratio:.2f}x 20d RV{tag})"
        bits.append(s)
    if facts.get("term_slope") is not None:
        ts = float(facts["term_slope"])
        ttag = " (backw)" if ts >= 1.15 else (" (contango)" if ts <= 0.9 else "")
        bits.append(f"term {ts:.2f}x{ttag}")
    if facts.get("implied_5d_move_pct") is not None:
        bits.append(f"5d implied ±{float(facts['implied_5d_move_pct']):.1f}%")
    if facts.get("put_call_skew") is not None:
        bits.append(f"P/C skew {float(facts['put_call_skew']) * 100:+.1f}v")
    if facts.get("vol_oi_ratio") is not None and facts.get("total_opt_vol"):
        vo = float(facts["vol_oi_ratio"])
        u_tag = " UNUSUAL" if vo >= 0.5 and int(facts["total_opt_vol"]) >= 2000 else ""
        pcr = f", P/C vol {float(facts['put_call_vol_ratio']):.2f}" if facts.get("put_call_vol_ratio") is not None else ""
        bits.append(f"opt vol {int(facts['total_opt_vol']):,} ({vo:.2f}x OI{u_tag}{pcr})")
    return ", ".join(bits)
