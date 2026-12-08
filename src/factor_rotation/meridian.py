"""Read-only, point-in-time client & local cache for the Meridian R2 Data Lake (`meridian-lake`).

Design invariants:
  1. Strictly READ-ONLY on R2 (never writes or deletes objects in `meridian-lake`).
  2. Ironclad point-in-time (PIT) gating on every query:
       - Event/snapshot feeds (`edgar_424b5`, `edgar_8k_distress`, `sleeve2`, `borrow`, `consensus`,
         `fred_credit`, `smallcap_spreads`, `etf_daily_holdings`, `opra_summary`, `earnings_dates_8k`)
         strictly filter `available_at <= as_of_utc`.
       - Sharadar `SF1` fundamentals strictly use `dimension in ('ART', 'ARQ')` (As-Reported, never
         restated `MRT`/`MRQ`/`MRY`) and filter `datekey <= as_of_date` (`datekey` = exact SEC filing date).
       - Sharadar `DAILY` valuation/market-cap strictly filters `date <= as_of_date` (and scales Sharadar's
         $M `marketcap`/`ev` to USD `$` to match Assay's convention).
  3. Local Parquet cache under `<data_root>/meridian/` so live screens, packets, feature builders, and
     replays execute in milliseconds without network dependency.
  4. Graceful degradation: if `/Users/michael/.config/assay/r2.env` (or `FR_MERIDIAN_ENV` / `R2_*`) is
     missing, `FR_MERIDIAN_OFF=1` is set, or the cache/network is unavailable, every read returns empty
     results without breaking any pass, screen, or unit test.
  5. Governance boundary (`PROJECT.md`): public primary/macro/hygiene queries (`corporate_actions`,
     `fundamental_card`, `dilution_distress`, `sleeve2_signals`, `credit_regime`, `market_caps`) are
     separated cleanly from shadow/side-record queries (`positioning`, `opra_iv`).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from . import storage
from .config import NY, settings

log = logging.getLogger(__name__)

DEFAULT_ENV_PATH = Path.home() / ".config" / "assay" / "r2.env"

# Secondary share-class mapping for Sharadar SF1 fundamentals (primary share class holds the 10-Q/10-K).
PRIMARY_CLASS_MAP: dict[str, str] = {
    "GOOG": "GOOGL",
    "FOX": "FOXA",
    "NWS": "NWSA",
    "BATRK": "BATRA",
    "LBTYK": "LBTYA",
    "LILAK": "LILA",
    "FWONK": "FWONA",
    "LSXMK": "LSXMA",
    "Z": "ZG",
    "UHAL B": "UHAL",
    "UHAL.B": "UHAL",
    "CWEN A": "CWEN",
    "CWEN.A": "CWEN",
    "HEI A": "HEI",
    "HEI.A": "HEI",
    "LEN B": "LEN",
    "LEN.B": "LEN",
}

# Corporate actions that deterministically mark a dead, delisted, or completed cash-buyout stock.
KILL_ACTIONS = frozenset({
    "acquisitioncash",
    "acquisitionby",
    "acquisitionelectcash",
    "acquisitioncashusd",
    "delisted",
    "regulatorydelisting",
    "voluntarydelisting",
    "bankruptcyliquidation",
})
NOTE_ACTIONS = frozenset({
    "split",
    "adrratiosplit",
    "spinoff",
    "spunofffrom",
    "spinoffdividend",
    "acquisitionstock",
    "mergerfrom",
    "mergerto",
    "tickerchangefrom",
    "tickerchangeto",
})

SF1_COLUMNS = [
    "ticker", "dimension", "datekey", "reportperiod", "calendardate", "fiscalperiod",
    "revenueusd", "gp", "ebitdausd", "opinc", "netinccmnusd", "fcf",
    "cashnequsd", "debtusd", "equityusd", "assets", "liabilities",
    "grossmargin", "netmargin", "ebitdamargin", "roa", "roe", "roic",
    "currentratio", "de", "shareswa", "sharesbas", "marketcap",
]

FRED_LABELS = {
    "BAMLH0A0HYM2": ("HY OAS", "bps"),
    "BAMLH0A3HYC": ("CCC OAS", "bps"),
    "BAMLC0A0CM": ("IG OAS", "bps"),
    "BAMLEMCBPIOAS": ("EM OAS", "bps"),
    "DGS10": ("10Y Yield", "%"),
    "DGS2": ("2Y Yield", "%"),
    "T10Y2Y": ("2s10s", "%"),
    "T10YIE": ("10Y Breakeven", "%"),
    "VIXCLS": ("VIX", ""),
    "VXVCLS": ("VXV (3m)", ""),
}

_MEM_LOCK = threading.Lock()
_MEM_CACHE: dict[tuple[str, int], pd.DataFrame] = {}
_GROUP_CACHE: dict[tuple[str, int, str], dict[str, pd.DataFrame]] = {}


def cache_dir() -> Path:
    return Path(settings().data_root) / "meridian"


def clear_memory_cache() -> None:
    with _MEM_LOCK:
        _MEM_CACHE.clear()
        _GROUP_CACHE.clear()


def _is_disabled() -> bool:
    return os.environ.get("FR_MERIDIAN_OFF", "").strip().lower() in ("1", "true", "yes")


def load_config(env_path: Path | None = None) -> dict[str, str]:
    """Read R2 credentials from env vars or `~/.config/assay/r2.env` (without mutating os.environ)."""
    if _is_disabled():
        return {}
    cfg: dict[str, str] = {}
    p = env_path or Path(os.environ.get("FR_MERIDIAN_ENV") or DEFAULT_ENV_PATH)
    if p.is_file():
        for line in p.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT", "R2_BUCKET", "R2_REGION"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def is_configured(env_path: Path | None = None) -> bool:
    cfg = load_config(env_path)
    return all(cfg.get(k) for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT", "R2_BUCKET"))


def _r2_fs(env_path: Path | None = None) -> tuple[pafs.S3FileSystem, str]:
    cfg = load_config(env_path)
    if not all(cfg.get(k) for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT", "R2_BUCKET")):
        raise RuntimeError("Meridian R2 credentials not configured (~/.config/assay/r2.env)")
    fs = pafs.S3FileSystem(
        access_key=cfg["R2_ACCESS_KEY_ID"],
        secret_key=cfg["R2_SECRET_ACCESS_KEY"],
        endpoint_override=cfg["R2_ENDPOINT"],
        region=cfg.get("R2_REGION", "auto"),
        connect_timeout=10.0,
        request_timeout=45.0,
    )
    return fs, cfg["R2_BUCKET"]


def norm_ticker(sym: str) -> str:
    """Normalize Assay ticker (`BRK B`, `BF-B`) to Sharadar / Meridian ticker (`BRK.B`, `BF.B`)."""
    s = (sym or "").strip().upper()
    if " " in s:
        s = s.replace(" ", ".")
    if "-" in s and not s.endswith("-USD"):
        s = s.replace("-", ".")
    return s


def primary_ticker(sym: str) -> str:
    """Resolve secondary share classes to their primary Sharadar SF1 ticker."""
    raw = (sym or "").strip().upper()
    if raw in PRIMARY_CLASS_MAP:
        return PRIMARY_CLASS_MAP[raw]
    n = norm_ticker(raw)
    return PRIMARY_CLASS_MAP.get(n, n)


def _to_utc(as_of: date | datetime | str | None) -> datetime:
    if as_of is None:
        return datetime.now(timezone.utc)
    if isinstance(as_of, datetime):
        return as_of.astimezone(timezone.utc) if as_of.tzinfo else as_of.replace(tzinfo=NY).astimezone(timezone.utc)
    if isinstance(as_of, date):
        # End of the given ET date (23:59:59 ET) when a bare date is passed.
        return datetime(as_of.year, as_of.month, as_of.day, 23, 59, 59, tzinfo=NY).astimezone(timezone.utc)
    s = str(as_of).strip()
    if len(s) == 10:
        d = date.fromisoformat(s)
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=NY).astimezone(timezone.utc)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=NY).astimezone(timezone.utc)


def _to_date(as_of: date | datetime | str | None) -> date:
    if as_of is None:
        return datetime.now(NY).date()
    if isinstance(as_of, datetime):
        return (as_of.astimezone(NY) if as_of.tzinfo else as_of).date()
    if isinstance(as_of, date):
        return as_of
    s = str(as_of).strip()
    if len(s) == 10:
        return date.fromisoformat(s)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (dt.astimezone(NY) if dt.tzinfo else dt).date()


def _write_parquet_atomic(df: pd.DataFrame, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        table = pa.Table.from_pandas(df, preserve_index=False)
        pq.write_table(table, tmp, compression="zstd")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return dest


def _read_cached(name: str) -> pd.DataFrame:
    """Read a cached local parquet table with mtime-keyed in-memory caching. Returns empty DataFrame if absent."""
    if _is_disabled():
        return pd.DataFrame()
    p = cache_dir() / name
    if not p.is_file():
        return pd.DataFrame()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return pd.DataFrame()
    key = (str(p.resolve()), mtime)
    with _MEM_LOCK:
        cached = _MEM_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        df = pd.read_parquet(p)
        if "available_at" in df.columns:
            df["_avail_utc"] = pd.to_datetime(df["available_at"], utc=True, errors="coerce")
        if "date" in df.columns and not pd.api.types.is_datetime64_any_dtype(df["date"]):
            df["_date_ts"] = pd.to_datetime(df["date"], errors="coerce")
        if "datekey" in df.columns and not pd.api.types.is_datetime64_any_dtype(df["datekey"]):
            df["_datekey_ts"] = pd.to_datetime(df["datekey"], errors="coerce")
    except Exception as e:  # noqa: BLE001
        log.warning("meridian_cache_read_failed file=%s error=%r", p, e)
        return pd.DataFrame()
    with _MEM_LOCK:
        for k in [k for k in _MEM_CACHE if k[0] == key[0] and k[1] != mtime]:
            _MEM_CACHE.pop(k, None)
        _MEM_CACHE[key] = df
    return df


def _by_ticker(name: str, ticker: str, col: str = "ticker") -> pd.DataFrame:
    """O(1) per-ticker slice backed by an mtime-keyed grouped dict cache."""
    if _is_disabled():
        return pd.DataFrame()
    p = cache_dir() / name
    if not p.is_file():
        return pd.DataFrame()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return pd.DataFrame()
    gkey = (str(p.resolve()), mtime, col)
    with _MEM_LOCK:
        gmap = _GROUP_CACHE.get(gkey)
    if gmap is None:
        df = _read_cached(name)
        if df.empty or col not in df.columns:
            return pd.DataFrame()
        gmap = {str(k): g for k, g in df.groupby(col, sort=False)}
        with _MEM_LOCK:
            for k in [k for k in _GROUP_CACHE if k[0] == gkey[0] and k[1] != mtime]:
                _GROUP_CACHE.pop(k, None)
            _GROUP_CACHE[gkey] = gmap
    return gmap.get(ticker, pd.DataFrame())


def _filter_available(df: pd.DataFrame, as_of: date | datetime | str, col: str = "available_at") -> pd.DataFrame:
    """Strictly enforce `available_at <= as_of_utc` (drops rows with null/unparseable timestamps)."""
    if df.empty or col not in df.columns:
        return df.iloc[0:0]
    cutoff = pd.Timestamp(_to_utc(as_of))
    ts = df["_avail_utc"] if (col == "available_at" and "_avail_utc" in df.columns) else pd.to_datetime(df[col], utc=True, errors="coerce")
    return df[ts.notna() & (ts <= cutoff)]


def _finite(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# ---------------------------------------------------------------------------
# Sync from R2 -> local cache (<data_root>/meridian/)
# ---------------------------------------------------------------------------

def _read_r2_pruned(
    fs: pafs.S3FileSystem,
    bucket: str,
    rel: str,
    *,
    date_col: str,
    since: str,
    columns: list[str] | None = None,
    extra_filter=None,
) -> pa.Table:
    """Fast row-group-pruned Parquet read from R2 with per-row-group retry (avoids hung S3 range reads)."""
    import pyarrow.compute as pc

    full_path = f"{bucket}/{rel}"
    pf = pq.ParquetFile(full_path, filesystem=fs, pre_buffer=False)
    schema = pf.schema_arrow
    idx = schema.get_field_index(date_col)
    cutoff_ts = pd.Timestamp(since)
    rgs: list[int] = []
    for i in range(pf.metadata.num_row_groups):
        st = pf.metadata.row_group(i).column(idx).statistics
        if st is None or not st.has_min_max or pd.Timestamp(st.max) >= cutoff_ts:
            rgs.append(i)
    use_cols = [c for c in columns if c in schema.names] if columns else None
    if not rgs:
        return pa.Table.from_pydict({c: [] for c in (use_cols or schema.names)})

    parts: list[pa.Table] = []
    cutoff_scalar = pa.scalar(cutoff_ts.to_pydatetime(), type=schema.field(date_col).type)
    for k, rg_i in enumerate(rgs, 1):
        for attempt in range(3):
            try:
                t = pf.read_row_group(rg_i, columns=use_cols, use_threads=False)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    raise
                log.warning("meridian_rg_retry rel=%s rg=%d attempt=%d err=%r", rel, rg_i, attempt + 1, e)
                time.sleep(1.5 * (attempt + 1))
                pf = pq.ParquetFile(full_path, filesystem=fs, pre_buffer=False)
        m = pc.greater_equal(t[date_col], cutoff_scalar)
        if extra_filter is not None:
            m = pc.and_(m, extra_filter(t))
        ft = t.filter(m)
        if ft.num_rows > 0:
            parts.append(ft)
        if k % 15 == 0 or k == len(rgs):
            log.info("meridian_pruned_progress rel=%s rgs=%d/%d", rel, k, len(rgs))
    if not parts:
        return pa.Table.from_pydict({c: [] for c in (use_cols or schema.names)})
    return pa.concat_tables(parts)


def _read_r2_concat(fs: pafs.S3FileSystem, bucket: str, prefix: str, suffix: str = ".parquet",
                    filter_fn=None) -> pd.DataFrame:
    infos = fs.get_file_info(pafs.FileSelector(f"{bucket}/{prefix}", recursive=True, allow_not_found=True))
    paths = sorted(i.path for i in infos if i.type == pafs.FileType.File and i.path.endswith(suffix))
    frames = []
    for p in paths:
        try:
            df = pq.read_table(p, filesystem=fs).to_pandas()
            if filter_fn is not None:
                df = filter_fn(df)
            if not df.empty:
                frames.append(df)
        except Exception as e:  # noqa: BLE001
            log.warning("meridian_concat_skip path=%s error=%r", p, e)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def sync(
    *,
    daily_since: str = "2026-01-01",
    sf1_since: str = "2024-01-01",
    actions_since: str = "2024-01-01",
    include_earnings_8k: bool = True,
    env_path: Path | None = None,
) -> dict[str, Any]:
    """Sync hot Meridian feeds into `<data_root>/meridian/` via PyArrow predicate pushdown (read-only on R2)."""
    t0 = time.monotonic()
    fs, bucket = _r2_fs(env_path)
    out_dir = cache_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"dir": str(out_dir), "tables": {}, "errors": {}}

    def _run(label: str, fn) -> None:
        t1 = time.monotonic()
        try:
            df = fn()
            _write_parquet_atomic(df, out_dir / label)
            summary["tables"][label] = {"rows": int(len(df)), "seconds": round(time.monotonic() - t1, 2)}
        except Exception as e:  # noqa: BLE001
            log.warning("meridian_sync_failed table=%s error=%r", label, e)
            summary["errors"][label] = f"{type(e).__name__}: {e}"[:200]

    _run("security_master.parquet", lambda: pq.read_table(f"{bucket}/ref/security_master.parquet", filesystem=fs).to_pandas())
    _run("fred_credit_daily.parquet", lambda: pq.read_table(f"{bucket}/macro/fred_credit_daily.parquet", filesystem=fs).to_pandas())
    _run("edgar_424b5_forward.parquet", lambda: pq.read_table(f"{bucket}/features/edgar_424b5_forward.parquet", filesystem=fs).to_pandas())
    _run("edgar_8k_distress_forward.parquet", lambda: pq.read_table(f"{bucket}/features/edgar_8k_distress_forward.parquet", filesystem=fs).to_pandas())
    _run("sleeve2_forward_extractions.parquet", lambda: pq.read_table(f"{bucket}/features/sleeve2_forward_extractions.parquet", filesystem=fs).to_pandas())
    _run("finra_si.parquet", lambda: pq.read_table(f"{bucket}/borrow/finra_si.parquet", filesystem=fs).to_pandas())
    _run("ibkr_borrow_all.parquet", lambda: _read_r2_concat(
        fs, bucket, "borrow", suffix=".parquet",
        filter_fn=lambda d: d[d["currency"] == "USD"] if "currency" in d.columns else pd.DataFrame(),
    ))
    _run("nasdaq_consensus_all.parquet", lambda: _read_r2_concat(fs, bucket, "consensus", suffix=".parquet"))
    _run("smallcap_spreads.parquet", lambda: pq.read_table(f"{bucket}/microstructure/smallcap_spreads/2026-12.parquet", filesystem=fs).to_pandas())
    _run("opra_summary_all.parquet", lambda: _read_r2_concat(fs, bucket, "options_iv", suffix="opra_summary.parquet"))
    _run("etf_daily_holdings_all.parquet", lambda: _read_r2_concat(
        fs, bucket, "panel/etf_daily_holdings", suffix="holdings.parquet",
        filter_fn=lambda d: d[["etf", "as_of_date", "available_at", "ticker", "weight_pct", "shares_or_par"]].copy()
        if {"etf", "as_of_date", "available_at", "ticker", "weight_pct"}.issubset(d.columns) else pd.DataFrame(),
    ))

    # Row-group-pruned slices of large Sharadar tables (skips 90%+ of historical row groups!)
    def _actions() -> pd.DataFrame:
        return _read_r2_pruned(fs, bucket, "vendor/sharadar/ACTIONS.parquet", date_col="date", since=actions_since).to_pandas()

    def _daily() -> pd.DataFrame:
        return _read_r2_pruned(fs, bucket, "vendor/sharadar/DAILY.parquet", date_col="date", since=daily_since).to_pandas()

    def _sf1() -> pd.DataFrame:
        import pyarrow.compute as pc
        return _read_r2_pruned(
            fs, bucket, "vendor/sharadar/SF1.parquet",
            date_col="datekey", since=sf1_since, columns=SF1_COLUMNS,
            extra_filter=lambda t: pc.is_in(t["dimension"], value_set=pa.array(["ART", "ARQ"])),
        ).to_pandas()

    _run("actions_recent.parquet", _actions)
    _run("daily_recent.parquet", _daily)
    _run("sf1_recent.parquet", _sf1)

    if include_earnings_8k:
        def _e8k() -> pd.DataFrame:
            df = pq.read_table(
                f"{bucket}/panel/earnings_dates_8k.parquet", filesystem=fs,
                columns=["ticker", "release_date", "filed_date", "time_et", "session", "available_at"],
            ).to_pandas()
            return df[df["release_date"] >= "2020-01-01"].copy()
        _run("earnings_dates_8k.parquet", _e8k)

    summary["synced_at"] = datetime.now(NY).isoformat(timespec="seconds")
    summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    storage.atomic_write_text(out_dir / "_sync_meta.json", json.dumps(summary, indent=2) + "\n")
    clear_memory_cache()
    return summary


def sync_backtest(*, start_date: str = "2021-01-01", force: bool = False, env_path: Path | None = None) -> dict[str, Any]:
    """Download multi-year survivorship-free Sharadar slice (`SEP`, `SFP`, `DAILY`, `SF1 ART/ARQ`, `ACTIONS`)
    into `<data_root>/meridian/backtest/` for fast offline 1–5 session quant research (`quant_lab.py`)."""
    t0 = time.monotonic()
    fs, bucket = _r2_fs(env_path)
    bdir = cache_dir() / "backtest"
    bdir.mkdir(parents=True, exist_ok=True)
    sf1_start = (date.fromisoformat(start_date) - timedelta(days=450)).isoformat()
    out: dict[str, Any] = {"dir": str(bdir), "start_date": start_date, "tables": {}}

    def _pull(label: str, r2_rel: str, cols: list[str] | None, *, date_col: str, since: str, extra_filter=None) -> None:
        dest = bdir / label
        if not force and dest.is_file() and dest.stat().st_size > 0:
            pf_local = pq.ParquetFile(dest)
            out["tables"][label] = {"rows": int(pf_local.metadata.num_rows), "cached": True}
            return
        t1 = time.monotonic()
        tbl = _read_r2_pruned(fs, bucket, r2_rel, date_col=date_col, since=since, columns=cols, extra_filter=extra_filter)
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
        pq.write_table(tbl, tmp, compression="zstd")
        os.replace(tmp, dest)
        out["tables"][label] = {"rows": int(tbl.num_rows), "seconds": round(time.monotonic() - t1, 2)}

    import pyarrow.compute as pc

    _pull(
        "sep.parquet", "vendor/sharadar/SEP.parquet",
        ["ticker", "date", "open", "high", "low", "close", "volume", "closeadj", "closeunadj"],
        date_col="date", since=start_date,
    )
    _pull(
        "sfp.parquet", "vendor/sharadar/SFP.parquet",
        ["ticker", "date", "open", "high", "low", "close", "volume", "closeadj"],
        date_col="date", since=start_date,
        extra_filter=lambda t: pc.is_in(
            t["ticker"],
            value_set=pa.array([
                "SPY", "IWM", "QQQ", "XBI", "SMH", "IGV", "KRE", "XOP", "OIH",
                "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC",
            ]),
        ),
    )
    _pull(
        "daily.parquet", "vendor/sharadar/DAILY.parquet",
        ["ticker", "date", "marketcap", "ev", "evebitda", "pe", "ps", "pb"],
        date_col="date", since=start_date,
    )
    _pull(
        "sf1.parquet", "vendor/sharadar/SF1.parquet",
        SF1_COLUMNS,
        date_col="datekey", since=sf1_start,
        extra_filter=lambda t: pc.is_in(t["dimension"], value_set=pa.array(["ART", "ARQ"])),
    )
    _pull(
        "actions.parquet", "vendor/sharadar/ACTIONS.parquet",
        ["date", "action", "ticker", "name", "value", "contraticker"],
        date_col="date", since=start_date,
    )
    out["synced_at"] = datetime.now(NY).isoformat(timespec="seconds")
    out["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    storage.atomic_write_text(bdir / "_meta.json", json.dumps(out, indent=2) + "\n")
    return out


def status() -> dict[str, Any]:
    """Report local Meridian cache status & freshness."""
    cdir = cache_dir()
    meta_p = cdir / "_sync_meta.json"
    meta = json.loads(meta_p.read_text()) if meta_p.is_file() else None
    files = {}
    if cdir.is_dir():
        for p in sorted(cdir.glob("*.parquet")):
            files[p.name] = {"mb": round(p.stat().st_size / (1024 * 1024), 2)}
    bmeta_p = cdir / "backtest" / "_meta.json"
    bmeta = json.loads(bmeta_p.read_text()) if bmeta_p.is_file() else None
    return {
        "configured": is_configured(),
        "disabled": _is_disabled(),
        "cache_dir": str(cdir),
        "cached_tables": len(files),
        "files": files,
        "last_sync": (meta or {}).get("synced_at"),
        "backtest_synced_at": (bmeta or {}).get("synced_at"),
    }


# ---------------------------------------------------------------------------
# 1. Public Primary / Macro / Corporate-Action Queries (Safe for Live Packets & Hygiene)
# ---------------------------------------------------------------------------

def corporate_actions(
    symbols: list[str] | set[str] | None = None,
    as_of: date | datetime | str | None = None,
    *,
    lookback_days: int = 90,
    forward_days: int = 14,
) -> dict[str, dict[str, Any]]:
    """Return `{symbol: {"kill": bool, "kill_reason": str|None, "events": [...]}}` from Sharadar ACTIONS.

    Note on `forward_days`: scheduled splits/delistings/buyouts are announced in advance (`ACTIONS.parquet`
    contains effective dates up to a few days ahead). `forward_days` is ONLY used when `as_of` is today (live);
    for historical point-in-time queries pass `forward_days=0`.
    """
    df = _read_cached("actions_recent.parquet")
    if df.empty:
        return {}
    ref_d = _to_date(as_of)
    lo = pd.Timestamp(ref_d - timedelta(days=lookback_days))
    hi = pd.Timestamp(ref_d + timedelta(days=max(0, forward_days)))
    dts = pd.to_datetime(df["date"])
    sub = df[(dts >= lo) & (dts <= hi)]
    if sub.empty:
        return {}

    sym_lookup: dict[str, str] | None = None
    if symbols is not None:
        sym_lookup = {norm_ticker(s): s for s in symbols}
        sub = sub[sub["ticker"].isin(sym_lookup.keys())]
    if sub.empty:
        return {}

    out: dict[str, dict[str, Any]] = {}
    for _, r in sub.sort_values("date").iterrows():
        t = str(r["ticker"])
        orig = sym_lookup[t] if sym_lookup is not None else t
        act = str(r["action"] or "").strip().lower()
        if act not in KILL_ACTIONS and act not in NOTE_ACTIONS:
            continue
        rec = out.setdefault(orig, {"kill": False, "kill_reason": None, "events": []})
        dt_s = pd.Timestamp(r["date"]).strftime("%Y-%m-%d")
        ev = {
            "date": dt_s,
            "action": act,
            "value": _finite(r.get("value")),
            "contra": None if pd.isna(r.get("contraticker")) or str(r.get("contraticker")) == "N/A" else str(r.get("contraticker")),
        }
        rec["events"].append(ev)
        if act in KILL_ACTIONS:
            rec["kill"] = True
            contra_s = f" by {ev['contra']}" if ev["contra"] else ""
            rec["kill_reason"] = f"Sharadar {act}{contra_s} ({dt_s})"
    return out


def market_caps(as_of: date | datetime | str | None = None) -> dict[str, dict[str, Any]]:
    """Exact daily Sharadar market cap (in USD `$`, converted from Sharadar's `$M`) and multiples <= `as_of`."""
    df = _read_cached("daily_recent.parquet")
    if df.empty:
        return {}
    ref_d = _to_date(as_of)
    dts = pd.to_datetime(df["date"])
    sub = df[dts <= pd.Timestamp(ref_d)]
    if sub.empty:
        return {}
    latest = sub.sort_values("date").drop_duplicates("ticker", keep="last")
    out: dict[str, dict[str, Any]] = {}
    for _, r in latest.iterrows():
        mc_m = _finite(r.get("marketcap"))
        if mc_m is None or mc_m <= 0:
            continue
        t = str(r["ticker"])
        out[t] = {
            "cap": round(mc_m * 1e6),
            "ev": round(ev_m * 1e6) if (ev_m := _finite(r.get("ev"))) is not None else None,
            "pe": _finite(r.get("pe")),
            "ps": _finite(r.get("ps")),
            "pb": _finite(r.get("pb")),
            "evebitda": _finite(r.get("evebitda")),
            "as_of": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
            "source": "meridian_sharadar",
        }
    return out


def fundamental_card(symbol: str, as_of: date | datetime | str | None = None) -> dict[str, Any]:
    """Strictly PIT (`ART`/`ARQ` `datekey <= as_of`, `DAILY.date <= as_of`) fundamental & balance-sheet card.

    Contains ONLY public SEC 10-Q/10-K accounting figures + market-cap valuation multiples (zero side facts).
    """
    ref_d = _to_date(as_of)
    t_daily = norm_ticker(symbol)
    t_sf1 = primary_ticker(symbol)
    card: dict[str, Any] = {}

    # Daily valuation multiples (date <= as_of)
    daily_df = _by_ticker("daily_recent.parquet", t_daily)
    if not daily_df.empty:
        dts = daily_df["_date_ts"] if "_date_ts" in daily_df.columns else pd.to_datetime(daily_df["date"])
        sub = daily_df[dts <= pd.Timestamp(ref_d)]
        if not sub.empty:
            r = sub.sort_values("date").iloc[-1]
            if (mc_m := _finite(r.get("marketcap"))) and mc_m > 0:
                card["market_cap_usd"] = round(mc_m * 1e6)
            if (ev_m := _finite(r.get("ev"))) is not None:
                card["ev_usd"] = round(ev_m * 1e6)
            for k in ("pe", "ps", "pb", "evebitda"):
                if (v := _finite(r.get(k))) is not None:
                    card[k] = round(v, 2)
            card["daily_as_of"] = pd.Timestamp(r["date"]).strftime("%Y-%m-%d")

    # Point-in-time As-Reported fundamentals (datekey <= as_of)
    sf1_df = _by_ticker("sf1_recent.parquet", t_sf1)
    if not sf1_df.empty:
        dk = sf1_df["_datekey_ts"] if "_datekey_ts" in sf1_df.columns else pd.to_datetime(sf1_df["datekey"])
        sub = sf1_df[dk <= pd.Timestamp(ref_d)]
        if not sub.empty:
            art = sub[sub["dimension"] == "ART"].sort_values("datekey")
            arq = sub[sub["dimension"] == "ARQ"].sort_values("datekey")
            if not art.empty:
                cur = art.iloc[-1]
                card["sf1_datekey"] = pd.Timestamp(cur["datekey"]).strftime("%Y-%m-%d")
                card["sf1_period"] = pd.Timestamp(cur["reportperiod"]).strftime("%Y-%m-%d")
                rev = _finite(cur.get("revenueusd"))
                ebitda = _finite(cur.get("ebitdausd"))
                opinc = _finite(cur.get("opinc"))
                netinc = _finite(cur.get("netinccmnusd"))
                fcf = _finite(cur.get("fcf"))
                cash = _finite(cur.get("cashnequsd"))
                debt = _finite(cur.get("debtusd"))
                mcap = card.get("market_cap_usd") or _finite(cur.get("marketcap"))
                if rev is not None:
                    card["revenue_ttm"] = round(rev)
                if ebitda is not None:
                    card["ebitda_ttm"] = round(ebitda)
                if fcf is not None:
                    card["fcf_ttm"] = round(fcf)
                if cash is not None:
                    card["cash_usd"] = round(cash)
                if debt is not None:
                    card["debt_usd"] = round(debt)
                if cash is not None and debt is not None:
                    net_cash = cash - debt
                    card["net_cash_usd"] = round(net_cash)
                    if mcap and mcap > 0:
                        card["net_cash_to_mcap"] = round(net_cash / mcap, 4)
                if fcf is not None and mcap and mcap > 0:
                    card["fcf_yield"] = round(fcf / mcap, 4)
                if rev and rev > 0 and opinc is not None:
                    card["op_margin"] = round(opinc / rev, 4)
                for col, key in (("grossmargin", "gross_margin"), ("netmargin", "net_margin"),
                                 ("currentratio", "current_ratio"), ("de", "debt_to_equity"), ("roic", "roic")):
                    if (v := _finite(cur.get(col))) is not None:
                        card[key] = round(v, 4)
                # Cash runway in quarters for cash-burning companies (critical for small-caps / biotech)
                if cash is not None and fcf is not None and fcf < 0:
                    q_burn = abs(fcf) / 4.0
                    if q_burn > 0:
                        card["cash_runway_qtrs"] = round(cash / q_burn, 1)
                # YoY revenue growth & YoY share dilution from ART row ~1 year prior
                if len(art) >= 5:
                    prev = art.iloc[-5]
                    prev_rev = _finite(prev.get("revenueusd"))
                    if rev is not None and prev_rev and prev_rev > 0:
                        card["rev_yoy"] = round(rev / prev_rev - 1.0, 4)
                    sh_now = _finite(cur.get("shareswa")) or _finite(cur.get("sharesbas"))
                    sh_prev = _finite(prev.get("shareswa")) or _finite(prev.get("sharesbas"))
                    if sh_now and sh_prev and sh_prev > 0:
                        card["share_dilution_yoy"] = round(sh_now / sh_prev - 1.0, 4)
            if not arq.empty and "rev_yoy" not in card and len(arq) >= 5:
                q_now = _finite(arq.iloc[-1].get("revenueusd"))
                q_prev = _finite(arq.iloc[-5].get("revenueusd"))
                if q_now is not None and q_prev and q_prev > 0:
                    card["rev_yoy"] = round(q_now / q_prev - 1.0, 4)
            if not arq.empty and len(arq) >= 5:
                q_now = _finite(arq.iloc[-1].get("revenueusd"))
                q_prev = _finite(arq.iloc[-5].get("revenueusd"))
                if q_now is not None and q_prev and q_prev > 0:
                    card["rev_q_yoy"] = round(q_now / q_prev - 1.0, 4)
    return card


def dilution_distress(
    symbol: str,
    as_of: date | datetime | str | None = None,
    *,
    takedown_days: int = 30,
    shelf_days: int = 90,
    distress_days: int = 30,
) -> dict[str, Any]:
    """Strictly PIT (`available_at <= as_of`) equity offering/shelf (`424B5`/`424B3`/`S-3`) & distress (`8-K 3.02/4.01/4.02/NT`)."""
    t = norm_ticker(symbol)
    ref_utc = _to_utc(as_of)
    ref_d = _to_date(as_of)
    out: dict[str, Any] = {
        "has_takedown_30d": False,
        "has_shelf_90d": False,
        "has_distress_30d": False,
        "takedowns": [],
        "shelves": [],
        "distress": [],
    }

    e424 = _filter_available(_by_ticker("edgar_424b5_forward.parquet", t), ref_utc)
    if not e424.empty:
        sub = e424
        lo_shelf = (ref_d - timedelta(days=shelf_days)).isoformat()
        lo_take = (ref_d - timedelta(days=takedown_days)).isoformat()
        for _, r in sub.sort_values("filed_date", ascending=False).iterrows():
            fd = str(r.get("filed_date") or "")
            fm = str(r.get("form") or "")
            if fd < lo_shelf:
                continue
            item = {"form": fm, "filed": fd, "accession": str(r.get("accession") or "")}
            if fm in ("424B5", "424B3") and fd >= lo_take:
                out["takedowns"].append(item)
                out["has_takedown_30d"] = True
            elif fm in ("S-3", "S-3ASR", "S-3/A"):
                out["shelves"].append(item)
                out["has_shelf_90d"] = True

    e8k = _filter_available(_by_ticker("edgar_8k_distress_forward.parquet", t), ref_utc)
    if not e8k.empty:
        sub = e8k
        lo_d = (ref_d - timedelta(days=distress_days)).isoformat()
        for _, r in sub.sort_values("filed_date", ascending=False).iterrows():
            fd = str(r.get("filed_date") or "")
            if fd < lo_d:
                continue
            out["distress"].append({
                "form": str(r.get("form") or ""),
                "items": str(r.get("items") or ""),
                "filed": fd,
                "accession": str(r.get("accession") or ""),
            })
            out["has_distress_30d"] = True
    return out


def sleeve2_signals(
    symbol: str,
    as_of: date | datetime | str | None = None,
    *,
    lookback_days: int = 120,
) -> dict[str, Any]:
    """Strictly PIT (`available_at <= as_of`) structured SMID 10-Q/10-K extraction from `sleeve2_forward_extractions`."""
    t = norm_ticker(symbol)
    df = _filter_available(_by_ticker("sleeve2_forward_extractions.parquet", t), as_of)
    if df.empty:
        return {}
    ref_d = _to_date(as_of)
    lo = (ref_d - timedelta(days=lookback_days)).isoformat()
    sub = df[(df["status"] == "ok") & (df["filed"] >= lo)]
    if sub.empty:
        return {}
    r = sub.sort_values("filed").iloc[-1]
    try:
        payload = json.loads(r["payload_json"]) if isinstance(r.get("payload_json"), str) else {}
    except (ValueError, TypeError):
        payload = {}
    signals = []
    for s in (payload.get("signals") or []):
        st = s.get("type")
        sd = s.get("direction")
        if st:
            signals.append(f"{st}:{sd}" if sd and sd != "none" else str(st))
    links = []
    for lk in (payload.get("links") or []):
        cp, rel = lk.get("counterparty"), lk.get("relation")
        if cp and rel:
            links.append(f"{rel}:{cp}")
    guidance = payload.get("guidance") or []
    return {
        "form": str(r.get("form") or ""),
        "filed": str(r.get("filed") or ""),
        "n_items": int(r.get("n_items") or 0),
        "signals": list(dict.fromkeys(signals))[:10],
        "links": list(dict.fromkeys(links))[:8],
        "guidance": guidance[:4],
    }


def credit_regime(as_of: date | datetime | str | None = None) -> dict[str, Any]:
    """Strictly PIT (`date < as_of_date`, prior completed trading session close) FRED credit & volatility regime.

    Note: `fred_credit_daily.parquet` stores daily unrevised market-close quotes (BofA OAS, Treasury yields,
    VIX/VXV) stamped with the lake's ingestion `snapshot_date` / `available_at`; filtering `date < ref_d`
    guarantees zero same-day lookahead while preserving full historical coverage for replay & feature studies.
    """
    df = _read_cached("fred_credit_daily.parquet")
    if df.empty:
        return {}
    ref_d = _to_date(as_of).isoformat()
    sub = df[df["date"] < ref_d]
    if sub.empty:
        return {}
    # Deduplicate (series, date) keeping latest snapshot
    sort_cols = ["series", "date", "available_at"] if "available_at" in sub.columns else ["series", "date"]
    sub = sub.sort_values(sort_cols).drop_duplicates(["series", "date"], keep="last")

    series_out: dict[str, dict[str, Any]] = {}
    for ser, g in sub.groupby("series"):
        g = g.dropna(subset=["value"]).sort_values("date")
        if g.empty:
            continue
        vals = g["value"].to_numpy(float)
        cur = float(vals[-1])
        chg5 = float(cur - vals[-6]) if len(vals) >= 6 else None
        chg20 = float(cur - vals[-21]) if len(vals) >= 21 else None
        series_out[str(ser)] = {
            "date": str(g["date"].iloc[-1]),
            "value": round(cur, 3),
            "chg_5d": round(chg5, 3) if chg5 is not None else None,
            "chg_20d": round(chg20, 3) if chg20 is not None else None,
        }

    out: dict[str, Any] = {"series": series_out}
    vix = (series_out.get("VIXCLS") or {}).get("value")
    vxv = (series_out.get("VXVCLS") or {}).get("value")
    if vix and vxv and vxv > 0:
        ratio = vix / vxv
        out["vix_vxv_ratio"] = round(ratio, 3)
        out["vol_backwardation"] = bool(ratio >= 1.0)
    hy = series_out.get("BAMLH0A0HYM2")
    if hy:
        out["hy_oas"] = hy["value"]
        out["hy_oas_chg_5d"] = hy["chg_5d"]
        out["hy_oas_chg_20d"] = hy["chg_20d"]
        # Credit stress flag: HY OAS widening >= 25 bp in 5 sessions or >= 50 bp in 20 sessions
        out["credit_stress"] = bool(
            (hy["chg_5d"] is not None and hy["chg_5d"] >= 0.25)
            or (hy["chg_20d"] is not None and hy["chg_20d"] >= 0.50)
        )
    ccc = series_out.get("BAMLH0A3HYC")
    if ccc:
        out["ccc_oas"] = ccc["value"]
        out["ccc_oas_chg_5d"] = ccc["chg_5d"]
    t2s10s = series_out.get("T10Y2Y")
    if t2s10s:
        out["t10y2y"] = t2s10s["value"]
    return out


# ---------------------------------------------------------------------------
# 2. Shadow / Side-Record Queries (NEVER shown to live passes without promotion!)
# ---------------------------------------------------------------------------

def positioning(symbol: str, as_of: date | datetime | str | None = None) -> dict[str, Any]:
    """Strictly PIT (`available_at <= as_of`) side/positioning bundle: consensus revisions, IBKR borrow velocity,
    FINRA short interest, small-cap SIP spread, and ETF daily holdings weight delta.

    Governance (`PROJECT.md`): for `paper/side.py`, `paper/features.py`, and offline `fr replay` A/B tests ONLY.
    """
    t = norm_ticker(symbol)
    ref_utc = _to_utc(as_of)
    out: dict[str, Any] = {}

    # 1. Nasdaq consensus revisions (nearest upcoming yearly & quarterly)
    sub = _filter_available(_by_ticker("nasdaq_consensus_all.parquet", t), ref_utc)
    if not sub.empty:
        latest_dt = sub["snapshot_date"].max()
        cur = sub[sub["snapshot_date"] == latest_dt]
        yr = cur[cur["kind"] == "yearly"].sort_values("period")
        pick = yr.iloc[0] if not yr.empty else cur.sort_values("period").iloc[0]
        up = _finite(pick.get("up_4w"))
        dn = _finite(pick.get("down_4w"))
        n_est = _finite(pick.get("n_est"))
        eps = _finite(pick.get("eps"))
        hi = _finite(pick.get("high"))
        lo = _finite(pick.get("low"))
        if up is not None and dn is not None:
            out["consensus_up_4w"] = up
            out["consensus_down_4w"] = dn
            denom = max(n_est or 0.0, up + dn, 1.0)
            out["rev_breadth_4w"] = round((up - dn) / denom, 4)
        if n_est is not None:
            out["consensus_n_est"] = n_est
        if eps is not None and abs(eps) > 0.05 and hi is not None and lo is not None:
            out["eps_dispersion"] = round((hi - lo) / abs(eps), 4)
        out["consensus_as_of"] = str(latest_dt)

    # 2. IBKR borrow fee & lendable share velocity (multi-day time series!)
    bor = _filter_available(_by_ticker("ibkr_borrow_all.parquet", t), ref_utc)
    if not bor.empty:
        sub = bor.sort_values("snapshot_date").drop_duplicates("snapshot_date", keep="last")
        cur = sub.iloc[-1]
        fee = _finite(cur.get("fee_rate_pct"))
        avail = _finite(cur.get("available_shares"))
        if fee is not None:
            out["borrow_fee_pct"] = round(fee, 4)
        if avail is not None:
            out["borrow_avail_shares"] = round(avail, 1)
        out["borrow_as_of"] = str(cur["snapshot_date"])
        if len(sub) >= 2:
            prev = sub.iloc[-min(len(sub), 6)]
            pfee = _finite(prev.get("fee_rate_pct"))
            pavail = _finite(prev.get("available_shares"))
            if fee is not None and pfee is not None:
                out["borrow_fee_chg_5d"] = round(fee - pfee, 4)
            if avail is not None and pavail and pavail > 0:
                out["borrow_avail_chg_5d"] = round((avail - pavail) / pavail, 4)

    # 3. FINRA bi-monthly short interest
    finra = _filter_available(_by_ticker("finra_si.parquet", t), ref_utc)
    if not finra.empty:
        cur = finra.sort_values("settlement_date").iloc[-1]
        if (dtc := _finite(cur.get("days_to_cover"))) is not None:
            out["finra_dtc"] = round(dtc, 3)
        if (chg := _finite(cur.get("chg_pct"))) is not None:
            out["finra_si_chg"] = round(chg, 4)
        if (sh := _finite(cur.get("short_shares"))) is not None:
            out["finra_short_shares"] = round(sh)
        out["finra_as_of"] = str(cur["settlement_date"])

    # 4. Small-cap SIP NBBO spread (median ok spread_bps on latest available date)
    spr = _filter_available(_by_ticker("smallcap_spreads.parquet", t), ref_utc)
    if not spr.empty:
        sub = spr[spr["status"] == "ok"]
        if not sub.empty:
            latest_d = sub["trade_date"].max()
            vals = sub[sub["trade_date"] == latest_d]["spread_bps"].dropna()
            if not vals.empty:
                out["smallcap_spread_bps"] = round(float(vals.median()), 1)

    # 5. ETF daily holdings weight change
    etfh = _filter_available(_by_ticker("etf_daily_holdings_all.parquet", t), ref_utc)
    if not etfh.empty:
        by_date = etfh.groupby("as_of_date")["weight_pct"].sum().sort_index()
        out["etf_total_weight_pct"] = round(float(by_date.iloc[-1]), 4)
        out["etf_count"] = int(etfh[etfh["as_of_date"] == by_date.index[-1]]["etf"].nunique())
        if len(by_date) >= 2:
            out["etf_weight_chg"] = round(float(by_date.iloc[-1] - by_date.iloc[0]), 4)
    return out


def opra_iv(symbol: str, as_of: date | datetime | str | None = None) -> dict[str, Any]:
    """Shadow-only OPRA IV/skew/term-structure summary (`available_at <= as_of`).
    Per PROJECT.md line 181, NEVER wire into live trade decisions unless explicitly promoted.
    """
    t = norm_ticker(symbol)
    df = _filter_available(_by_ticker("opra_summary_all.parquet", t), as_of)
    if df.empty:
        return {}
    sub = df[df["status"] == "ok"].sort_values("snapshot_date")
    if sub.empty:
        return {}
    r = sub.iloc[-1]
    out: dict[str, Any] = {"as_of": str(r["snapshot_date"])}
    for col in ("iv_30d", "iv_90d", "term_slope_30_90", "skew_25d", "implied_move_pct",
                "put_call_volume_ratio", "total_option_volume"):
        if (v := _finite(r.get(col))) is not None:
            out[col] = round(v, 4)
    return out


# ---------------------------------------------------------------------------
# 3. Clean Compact Formatters for Research Packets & Replay Dossiers
# ---------------------------------------------------------------------------

def _fmt_usd(v: float) -> str:
    av = abs(v)
    sgn = "-" if v < 0 else ""
    if av >= 1e12:
        return f"{sgn}${av / 1e12:.2f}T"
    if av >= 1e9:
        return f"{sgn}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sgn}${av / 1e6:.0f}M"
    return f"{sgn}${av:,.0f}"


def format_credit_markdown(as_of: date | datetime | str | None = None) -> str:
    """Markdown section for `MARKET.md` summarizing FRED credit spreads & vol term structure."""
    reg = credit_regime(as_of)
    ser = reg.get("series") or {}
    if not ser:
        return ""
    lines = ["## Credit Spreads & Volatility Term Structure (FRED via Meridian)"]
    bits = []
    for code in ("BAMLH0A0HYM2", "BAMLH0A3HYC", "BAMLC0A0CM", "BAMLEMCBPIOAS"):
        if row := ser.get(code):
            lbl = FRED_LABELS[code][0]
            val_bp = row["value"] * 100.0
            c5 = f" ({row['chg_5d'] * 100:+.0f}bp/5d)" if row.get("chg_5d") is not None else ""
            bits.append(f"**{lbl}:** {val_bp:.0f}bp{c5}")
    if bits:
        lines.append("- " + " | ".join(bits))
    rates = []
    for code in ("DGS10", "DGS2", "T10Y2Y", "T10YIE"):
        if row := ser.get(code):
            lbl = FRED_LABELS[code][0]
            c5 = f" ({row['chg_5d']:+.2f}/5d)" if row.get("chg_5d") is not None else ""
            rates.append(f"**{lbl}:** {row['value']:.2f}%{c5}")
    if rates:
        lines.append("- " + " | ".join(rates))
    if reg.get("vix_vxv_ratio") is not None:
        vix_v = (ser.get("VIXCLS") or {}).get("value")
        vxv_v = (ser.get("VXVCLS") or {}).get("value")
        state = "BACKWARDATION (acute stress)" if reg.get("vol_backwardation") else "contango (normal)"
        lines.append(f"- **Vol curve (VIX/VXV):** {vix_v:.1f} / {vxv_v:.1f} = {reg['vix_vxv_ratio']:.2f} ({state})")
    if reg.get("credit_stress"):
        lines.append("- **Regime note:** High-yield credit spreads are widening materially — elevate caution on leveraged small-cap longs.")
    return "\n".join(lines)


def format_primary_card_line(symbol: str, as_of: date | datetime | str | None = None) -> str:
    """Compact 1-line PIT primary fundamental + dilution summary for replay `--meridian` & packet headers."""
    fc = fundamental_card(symbol, as_of)
    dd = dilution_distress(symbol, as_of)
    bits: list[str] = []
    if fc.get("market_cap_usd"):
        bits.append(f"MCap {_fmt_usd(fc['market_cap_usd'])}")
    if fc.get("evebitda") is not None and -100 < fc["evebitda"] < 200:
        bits.append(f"EV/EBITDA {fc['evebitda']:.1f}x")
    elif fc.get("ps") is not None and 0 < fc["ps"] < 100:
        bits.append(f"P/S {fc['ps']:.1f}x")
    if fc.get("rev_yoy") is not None:
        bits.append(f"Rev YoY {fc['rev_yoy'] * 100:+.0f}%")
    if fc.get("fcf_yield") is not None and -2.0 < fc["fcf_yield"] < 1.0:
        bits.append(f"FCF Yld {fc['fcf_yield'] * 100:+.1f}%")
    if fc.get("gross_margin") is not None:
        bits.append(f"GM {fc['gross_margin'] * 100:.0f}%")
    if fc.get("net_cash_to_mcap") is not None:
        bits.append(f"NetCash {fc['net_cash_to_mcap'] * 100:+.0f}% MCap")
    if fc.get("cash_runway_qtrs") is not None and fc["cash_runway_qtrs"] < 16:
        bits.append(f"Runway ~{fc['cash_runway_qtrs']:.1f}Q")
    if fc.get("share_dilution_yoy") is not None and abs(fc["share_dilution_yoy"]) >= 0.03:
        bits.append(f"ShrChg {fc['share_dilution_yoy'] * 100:+.1f}% YoY")
    if dd.get("has_takedown_30d"):
        forms = "/".join(sorted({x["form"] for x in dd["takedowns"]}))
        bits.append(f"ALERT:{forms} offering ({dd['takedowns'][0]['filed']})")
    elif dd.get("has_shelf_90d"):
        bits.append(f"Shelf:{dd['shelves'][0]['form']} ({dd['shelves'][0]['filed']})")
    if dd.get("has_distress_30d"):
        d0 = dd["distress"][0]
        tag = f"{d0['form']} {d0['items']}".strip()
        bits.append(f"DISTRESS:{tag} ({d0['filed']})")
    return ", ".join(bits)


def format_borrow_line(symbol: str, as_of: date | datetime | str | None = None) -> str:
    """Compact PIT IBKR borrow-fee velocity line for shadow/replay A/B only (never live packets)."""
    pos = positioning(symbol, as_of)
    if not pos:
        return ""
    bits: list[str] = []
    if pos.get("ibkr_fee_pct") is not None:
        s = f"IBKR fee {pos['ibkr_fee_pct']:.2f}%"
        if pos.get("ibkr_fee_chg_5d") is not None:
            s += f" (5d {pos['ibkr_fee_chg_5d']:+.2f}%)"
        bits.append(s)
    if pos.get("ibkr_avail_chg_5d") is not None:
        bits.append(f"lendable 5d {pos['ibkr_avail_chg_5d'] * 100:+.0f}%")
    return ", ".join(bits)


def format_primary_packet_section(symbol: str, as_of: date | datetime | str | None = None) -> str:
    """Rich primary-source markdown block (SEC 10-Q/10-K financials, offerings/distress, SMID 10-Q deltas)
    for `<SYMBOL>.md` research packets. Contains ZERO side facts (no consensus, no short interest, no borrow)."""
    fc = fundamental_card(symbol, as_of)
    dd = dilution_distress(symbol, as_of)
    s2 = sleeve2_signals(symbol, as_of)
    lines: list[str] = []

    if fc:
        lines.append("## Point-in-Time SEC Financial Profile (Sharadar ART/ARQ + Daily Valuation)")
        val_bits = []
        if fc.get("market_cap_usd"):
            val_bits.append(f"Market Cap: **{_fmt_usd(fc['market_cap_usd'])}**")
        if fc.get("ev_usd"):
            val_bits.append(f"EV: {_fmt_usd(fc['ev_usd'])}")
        if fc.get("evebitda") is not None:
            val_bits.append(f"EV/EBITDA: {fc['evebitda']:.1f}x")
        if fc.get("pe") is not None:
            val_bits.append(f"P/E: {fc['pe']:.1f}x")
        if fc.get("ps") is not None:
            val_bits.append(f"P/S: {fc['ps']:.1f}x")
        if val_bits:
            lines.append("- **Valuation:** " + " | ".join(val_bits) + (f" _(as of {fc['daily_as_of']})_" if fc.get("daily_as_of") else ""))

        op_bits = []
        if fc.get("revenue_ttm") is not None:
            op_bits.append(f"TTM Rev: {_fmt_usd(fc['revenue_ttm'])}")
        if fc.get("rev_yoy") is not None:
            op_bits.append(f"Rev YoY: {fc['rev_yoy'] * 100:+.1f}%")
        if fc.get("rev_q_yoy") is not None:
            op_bits.append(f"Last Q YoY: {fc['rev_q_yoy'] * 100:+.1f}%")
        if fc.get("gross_margin") is not None:
            op_bits.append(f"Gross Margin: {fc['gross_margin'] * 100:.1f}%")
        if fc.get("op_margin") is not None:
            op_bits.append(f"Op Margin: {fc['op_margin'] * 100:.1f}%")
        if fc.get("fcf_ttm") is not None:
            op_bits.append(f"TTM FCF: {_fmt_usd(fc['fcf_ttm'])}")
        if op_bits:
            lines.append("- **Operations:** " + " | ".join(op_bits) + (f" _(filed {fc['sf1_datekey']})_" if fc.get("sf1_datekey") else ""))

        bs_bits = []
        if fc.get("cash_usd") is not None:
            bs_bits.append(f"Cash: {_fmt_usd(fc['cash_usd'])}")
        if fc.get("debt_usd") is not None:
            bs_bits.append(f"Debt: {_fmt_usd(fc['debt_usd'])}")
        if fc.get("net_cash_to_mcap") is not None:
            bs_bits.append(f"Net Cash / MCap: {fc['net_cash_to_mcap'] * 100:+.1f}%")
        if fc.get("current_ratio") is not None:
            bs_bits.append(f"Current Ratio: {fc['current_ratio']:.2f}x")
        if fc.get("cash_runway_qtrs") is not None:
            bs_bits.append(f"**Cash Runway: ~{fc['cash_runway_qtrs']:.1f} quarters** (at TTM FCF burn)")
        if fc.get("share_dilution_yoy") is not None:
            bs_bits.append(f"Share Count YoY: {fc['share_dilution_yoy'] * 100:+.1f}%")
        if bs_bits:
            lines.append("- **Balance Sheet & Dilution:** " + " | ".join(bs_bits))
        lines.append("")

    if dd.get("has_takedown_30d") or dd.get("has_shelf_90d") or dd.get("has_distress_30d"):
        lines.append("## Equity Offering / Shelf & Distress Filings (SEC EDGAR via Meridian)")
        for x in dd.get("takedowns") or []:
            lines.append(f"- **DILUTION ALERT — {x['form']}** filed `{x['filed']}` (accession `{x['accession']}`)")
        for x in dd.get("shelves") or []:
            lines.append(f"- **Active Shelf — {x['form']}** filed `{x['filed']}` (accession `{x['accession']}`)")
        for x in dd.get("distress") or []:
            itm = f" Items {x['items']}" if x.get("items") else ""
            lines.append(f"- **DISTRESS / UNREGISTERED EQUITY — {x['form']}{itm}** filed `{x['filed']}` (accession `{x['accession']}`)")
        lines.append("")

    if s2 and (s2.get("signals") or s2.get("guidance") or s2.get("links")):
        lines.append(f"## Structured {s2['form']} Extractions (Filed {s2['filed']})")
        if s2.get("signals"):
            lines.append("- **10-Q/10-K Signals:** " + ", ".join(s2["signals"]))
        if s2.get("guidance"):
            g_bits = []
            for g in s2["guidance"]:
                m = g.get("metric") or "metric"
                d = g.get("direction") or ""
                lo, hi, u = g.get("low"), g.get("high"), g.get("unit") or ""
                rng = f"{lo}-{hi}{u}" if lo is not None and hi is not None else (f"{lo or hi}{u}" if (lo or hi) is not None else "")
                g_bits.append(f"{m} ({d} {rng})".strip())
            lines.append("- **Guidance Items:** " + "; ".join(g_bits))
        if s2.get("links"):
            lines.append("- **Disclosed Counterparties:** " + ", ".join(s2["links"]))
        lines.append("")

    return "\n".join(lines).strip()
