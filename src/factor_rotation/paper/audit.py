"""`fr audit`: the verdict table audited the same way every time, from a cache, in a few hundred lines of output.

An audit used to mean an agent re-reading `journal/dataset/`, re-deriving what the columns mean, replaying every
plan with one-off scripts and printing whole tables into its context. This module does that work once and keeps it:

    <data_root>/audits/cache/replay.parquet    each verdict's plan replayed from a price the book could trade
    <data_root>/audits/cache/meridian.parquet  each stock verdict's point-in-time Meridian card
    <data_root>/audits/cache/frame.parquet     the verdict table with both joined on, rebuilt only when
                                               verdicts.csv or the latest daily bar changes
    <data_root>/audits/history.jsonl           the headline numbers of each report, so the next one shows what moved

A settled verdict's replay never changes, so it is computed once; open verdicts are redone when a new bar arrives.
It reads the journal and the lake's local cache and writes only under `<data_root>/audits/`: it never touches the
dataset, the scoring code or an order.

What it adds to the dataset's own columns (`fr audit guide` prints this for an agent):
    te_bps       the default plan from a tradeable entry: the session's regular open for a night verdict (the night
                 mark is an after-hours price the book has never filled at: overnight spreads have a 17% median, so
                 every night take since 2026-11-25 has queued for 8:35 AM CT), the pass's own mark otherwise, blank
                 where the book could not have entered (tradeable == "no"). For an open verdict it is the mark so far.
    te_own_bps   the same for the judge's own legs and plan
    te_d1, te_after   that plan at its first close, and what it did after that
    gap_bps      night verdicts: how far the position moved in its own direction between the mark and the open
    m_*          Meridian, as of the verdict's recorded_at: fcf_yield, dilution, runway, net_cash, rev_yoy, gm,
                 op_margin, roic, takedown, shelf, distress
    buckets      atr_b, rsi_b, cap_b, volr_b, trend_dir, with_1d, fcf (burning / profitable), exit
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from datetime import time as dtime
from pathlib import Path

import numpy as np
import pandas as pd

from .. import bars, profiles, storage
from ..config import NY, settings
from . import dataset

CODE = 1                      # bump when a cached column's meaning changes: every cache is rebuilt
NIGHT = ("night", "late", "late2", "late3", "late4")
OUTCOMES = {"te": "te_bps", "own": "te_own_bps", "real": "paper_bps", "mark": "mark_bps", "usd": "pnl_usd"}
MERIDIAN = ("fcf_yield", "dilution", "runway", "net_cash", "rev_yoy", "gm", "op_margin", "roic")
# Days a lake feed may go without a new row before it is called stale (a weekend plus a session by default).
FEED_DAYS = {"finra_si.parquet": 21, "security_master.parquet": 14, "sf1_recent.parquet": 6, "smallcap_spreads.parquet": 6}
FEED_DAYS_DEFAULT = 4
REMOTE = {"security_master.parquet": "ref/security_master.parquet", "fred_credit_daily.parquet": "macro/fred_credit_daily.parquet",
          "edgar_424b5_forward.parquet": "features/edgar_424b5_forward.parquet",
          "edgar_8k_distress_forward.parquet": "features/edgar_8k_distress_forward.parquet",
          "sleeve2_forward_extractions.parquet": "features/sleeve2_forward_extractions.parquet",
          "finra_si.parquet": "borrow/finra_si.parquet", "earnings_dates_8k.parquet": "panel/earnings_dates_8k.parquet"}
DATE_COLS = ("available_at", "date", "datekey", "snapshot_date", "as_of_date")
REMOTE_PREFIX = {"ibkr_borrow_all.parquet": "borrow", "nasdaq_consensus_all.parquet": "consensus",
                 "opra_summary_all.parquet": "options_iv", "etf_daily_holdings_all.parquet": "panel/etf_daily_holdings"}
DERIVED = {
    "take": "True for a take", "night": "True for a night-kind pass (scored from the next open)",
    "tradeable": "yes, no or unknown: could the book have entered it the way it enters takes",
    "te_bps": "default plan from a tradeable entry, bp before costs (so far, for an open verdict)",
    "te_own_bps": "the judge's own legs and plan from a tradeable entry",
    "te_d1": "the default plan at its first close", "te_after": "te_bps minus te_d1",
    "te_status": "time, stopped or open, for the tradeable-entry replay",
    "mark_bps": "default plan from the pass's mark (default_plan_bps, plus the mark so far for an open verdict)",
    "gap_bps": "night verdicts: the position's move in its own direction from the mark to the open",
    "exit": "stopped, time limit, review or closed by hand (closed trades)", "filled": "True when the take filled",
    "fcf": "burning (free cash flow <= 0) or profitable, from Meridian", "atr_b": "ATR bucket", "rsi_b": "RSI bucket",
    "cap_b": "market-cap bucket", "volr_b": "volume-ratio bucket", "trend_dir": "with trend, against trend or mixed",
    "age": "sessions since the verdict's own, counting it", "vault": "True for a session after the lab's sandbox line",
    "with_1d": "follows or fades the last session's move", "first_look": "True unless it repeats a verdict of the last three sessions",
    **{f"m_{k}": f"Meridian {k}, point in time at recorded_at" for k in (*MERIDIAN, "takedown", "shelf", "distress", "has_card")},
}


def folder() -> Path:
    root = Path(settings().data_root) / "audits"
    name = profiles.active().name
    return root if name == "swing" else root / name


def _cache() -> Path:
    d = folder() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tf(s: pd.Series) -> pd.Series:
    return s.map({True: True, False: False, "True": True, "False": False})


def _sessions() -> list[str]:
    """Every session with a daily bar, oldest first."""
    return sorted(pd.to_datetime(bars.load(["SPY"])["date"]).dt.strftime("%Y-%m-%d"))


def sandbox_line() -> str | None:
    """The lab's line (paper/lab.py): sessions after it are its holdout vault."""
    try:
        from . import lab
        return str(lab.load_config()["sandbox_until"])
    except Exception:   # noqa: BLE001 - no lab, no line
        return None


def sandbox_only() -> bool:
    """A department's run sees the sandbox and nothing after it. Evaluation and the owner see the whole record."""
    run = os.environ.get("FR_ORG_RUN", "")
    return bool(run) and not run.startswith("evaluation/")


def stale() -> str | None:
    """Set when a pass has recorded since verdicts.csv was built."""
    from . import proposals
    built = (dataset.folder() / "verdicts.csv").stat().st_mtime
    newest = max((q.stat().st_mtime for q in (proposals.root() / "proposals").glob("*.json")), default=0)
    return "verdicts.csv is older than the latest recorded pass: add --refresh to rebuild it first." if newest > built + 60 else None


def _read(path: Path) -> pd.DataFrame:
    try:
        return pd.read_parquet(path) if path.exists() else pd.DataFrame()
    except Exception:   # noqa: BLE001 - a torn or old cache is rebuilt, never trusted
        return pd.DataFrame()


def _write(df: pd.DataFrame, path: Path) -> None:
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


# ----------------------------------------------------------------------------------------------- the cached replay

def _replays(df: pd.DataFrame, bar: str, force: bool = False) -> pd.DataFrame:
    """One row per verdict: its default and own plan replayed from the pass's mark and from a tradeable entry."""
    from . import entries, learn, proposals

    path = _cache() / "replay.parquet"
    old = pd.DataFrame() if force else _read(path)
    settled = set(df.loc[df["settled"], "id"])
    keep = old[(old["code"] == CODE) & (old["final"] | (old["bar"] == bar))] if len(old) else old
    done = set(keep["id"]) if len(keep) else set()
    todo = [p for p in proposals.every() if p["id"] not in done and p.get("plan") and (p["long"] or p["short"])]
    if not todo:
        return keep
    hedges = {h for p in todo if (h := (p.get("signal") or {}).get("hedge"))}
    symbols = sorted({s for p in todo for s in [*p["long"], *p["short"]]} | hedges | {"SPY"})
    px = bars.load(symbols)
    indexed = learn._index_bars(px)
    ix = bars.load_intraday([s for s in symbols if s in (set(learn.intraday_symbols()) | hedges)])
    opens = {(r.symbol, pd.Timestamp(r.date).date()): (r.open * r.raw_close / r.close if r.close else r.open)
             for r in px[["symbol", "date", "open", "close", "raw_close"]].itertuples()}
    rows = []
    for p in todo:
        legs, plan = learn._default_legs_and_plan(p)
        row = {"id": p["id"], "code": CODE, "bar": bar, "final": p["id"] in settled}
        try:
            d = learn._mark_outcome(p, px, ix, override_legs=legs, override_plan=plan, _indexed=indexed)
            o = learn._mark_outcome(p, px, ix, _indexed=indexed)
        except Exception:   # noqa: BLE001 - an unpriceable verdict stays blank; the dataset says why
            d = o = None
        row["mark_bps"], row["mark_own_bps"] = (d or {}).get("bps"), (o or {}).get("bps")
        te, te_own = d, o
        if p["pass"] in NIGHT:
            te = te_own = None
            ses = datetime.fromisoformat(p["session"]).date()
            m = entries.marks(ses, p["pass"])
            need = {*legs[0], *legs[1], *p["long"], *p["short"], "SPY"}
            if m and all(opens.get((s, ses), 0) > 0 for s in need):
                at = {"at": datetime.combine(ses, dtime(9, 30), tzinfo=NY).isoformat(),
                      "prices": {**m["prices"], **{s: float(opens[(s, ses)]) for s in need}}}
                try:
                    te = learn._mark_outcome(p, px, ix, override_legs=legs, override_plan=plan, marks=at, anchor=ses, _indexed=indexed)
                    te_own = learn._mark_outcome(p, px, ix, marks=at, anchor=ses, _indexed=indexed)
                except Exception:   # noqa: BLE001
                    te = te_own = None
                mp = m["prices"]
                if all(mp.get(s) for s in [*legs[0], *legs[1]]):
                    move = [float(np.mean([opens[(s, ses)] / mp[s] - 1 for s in ss])) if ss else 0.0 for ss in legs]
                    row["gap_bps"] = (move[0] - move[1]) * 1e4
        row["te_bps"], row["te_own_bps"] = (te or {}).get("bps"), (te_own or {}).get("bps")
        row["te_status"] = (te or {}).get("status")
        row["te_path"] = json.dumps([round(float(v), 1) for _, v in ((te or {}).get("path") or [])])
        rows.append(row)
    new = pd.DataFrame(rows)
    for c in ("mark_bps", "mark_own_bps", "te_bps", "te_own_bps", "gap_bps"):
        new[c] = pd.to_numeric(new.get(c), errors="coerce")
    out = pd.concat([keep, new], ignore_index=True) if len(keep) else new
    _write(out, path)
    return out


def _meridian(df: pd.DataFrame, force: bool = False) -> pd.DataFrame:
    """Each stock verdict's point-in-time Meridian card. As of recorded_at it never changes, so it is read once."""
    from .. import meridian

    path = _cache() / "meridian.parquet"
    old = pd.DataFrame() if force else _read(path)
    done = set(old["id"]) if len(old) else set()
    todo = df[(df["kind"] == "stock") & ~df["id"].isin(done)]
    if not len(todo):
        return old
    rows = []
    for vid, name, at in zip(todo["id"], todo["name"], todo["recorded_at"]):
        try:
            fc, dd = meridian.fundamental_card(name, at), meridian.dilution_distress(name, at)
        except Exception:   # noqa: BLE001 - a name the lake does not know has no card
            fc, dd = {}, {}
        rows.append({"id": vid, "m_has_card": bool(fc.get("sf1_datekey")), "m_fcf_yield": fc.get("fcf_yield"),
                     "m_dilution": fc.get("share_dilution_yoy"), "m_runway": fc.get("cash_runway_qtrs"),
                     "m_net_cash": fc.get("net_cash_to_mcap"), "m_rev_yoy": fc.get("rev_yoy"), "m_gm": fc.get("gross_margin"),
                     "m_op_margin": fc.get("op_margin"), "m_roic": fc.get("roic"), "m_takedown": bool(dd.get("has_takedown_30d")),
                     "m_shelf": bool(dd.get("has_shelf_90d")), "m_distress": bool(dd.get("has_distress_30d"))})
    new = pd.DataFrame(rows)
    for k in MERIDIAN:
        new[f"m_{k}"] = pd.to_numeric(new[f"m_{k}"], errors="coerce")
    # A sync that brought nothing (the lake unreachable) must not be remembered as "no card".
    new = new[new["m_has_card"] | new["m_takedown"] | new["m_shelf"] | new["m_distress"]] if not new["m_has_card"].any() else new
    out = pd.concat([old, new], ignore_index=True) if len(old) else new
    if len(out):
        _write(out, path)
    return out


def _bucket(s: pd.Series, edges: list[float], labels: list[str]) -> pd.Series:
    return pd.cut(pd.to_numeric(s, errors="coerce"), edges, labels=labels).astype(object)


def derive(f: pd.DataFrame) -> pd.DataFrame:
    """The columns that are cheap to work out from the rest. Pure: tests call it on a hand-made frame."""
    f = f.copy()

    def col(name: str) -> pd.Series:       # a column the book does not have (the small-cap book never trades) is blank
        return f[name] if name in f else pd.Series(np.nan, index=f.index, dtype=object)

    def num(name: str) -> pd.Series:
        return pd.to_numeric(col(name), errors="coerce")

    f["take"] = f["decision"] == "take"
    f["night"] = f["pass"].isin(NIGHT)
    f["first_look"] = col("repeat_of").isna()
    f["tradeable"] = _tf(col("tradeable")).map({True: "yes", False: "no"}).fillna("unknown")
    blocked = ~f["night"] & (f["tradeable"] == "no")       # a night verdict enters at the open, whatever its night spread
    for c in ("te_bps", "te_own_bps"):
        f[c] = num(c).mask(blocked)
    f["te_status"] = col("te_status")
    path = col("te_path").map(lambda s: json.loads(s) if isinstance(s, str) and s else [])
    f["te_d1"] = path.map(lambda b: b[0] if len(b) > 1 else np.nan).astype(float).mask(blocked)
    f["te_after"] = f["te_bps"] - f["te_d1"]
    f["filled"] = col("fill_status") == "filled"
    f["exit"] = col("exit_reason").map(lambda v: v.split(":")[0] if isinstance(v, str) else None)
    long = f["direction"] == "long"
    f["atr_b"] = _bucket(num("atr_pct") * 100, [0, 2, 3, 4.5, 1e3], ["<2%", "2-3%", "3-4.5%", ">4.5%"])
    f["rsi_b"] = _bucket(num("rsi"), [0, 30, 45, 55, 70, 100], ["<30", "30-45", "45-55", "55-70", ">70"])
    f["cap_b"] = _bucket(num("market_cap") / 1e9, [0, 3, 10, 30, 100, 1e6], ["<3B", "3-10B", "10-30B", "30-100B", ">100B"])
    f["volr_b"] = _bucket(num("vol_ratio"), [0, 1, 2, 4, 1e6], ["<1x", "1-2x", "2-4x", ">4x"])
    tr = col("trend")
    with_ = ((tr == "up") & long) | ((tr == "down") & ~long)
    f["trend_dir"] = np.where(tr.isna(), None, np.where(with_, "with trend", np.where(tr == "mixed", "mixed", "against trend")))
    r1 = num("ret_1d") * np.where(long, 1, -1)
    f["with_1d"] = np.where(r1.isna(), None, np.where(r1 > 0, "follows", "fades"))
    fy = num("m_fcf_yield")
    f["fcf"] = np.where(fy.isna(), None, np.where(fy > 0, "profitable", "burning"))
    return f


def build(force: bool = False) -> pd.DataFrame:
    """The audit frame: read from the cache when verdicts.csv and the latest bar are what they were."""
    vpath = dataset.folder() / "verdicts.csv"
    st, days, line = vpath.stat(), _sessions(), sandbox_line()
    bar = days[-1] if days else ""
    key = {"code": CODE, "mtime": st.st_mtime_ns, "size": st.st_size, "bar": bar, "line": line}
    fpath, kpath = _cache() / "frame.parquet", _cache() / "frame.json"
    if not force and fpath.exists() and kpath.exists() and json.loads(kpath.read_text()) == key:
        return pd.read_parquet(fpath)
    t0 = time.monotonic()
    df = pd.read_csv(vpath, low_memory=False)
    df["settled"] = _tf(df["settled"]).fillna(False).astype(bool)
    f = df.merge(_replays(df, bar, force).drop(columns=["code", "bar", "final"], errors="ignore"), on="id", how="left")
    mer = _meridian(df, force)
    f = derive(f.merge(mer, on="id", how="left") if len(mer) else f)
    f["age"] = len(days) - np.searchsorted(np.array(days), f["session"].astype(str).to_numpy(), side="left")
    f["vault"] = f["session"] > line if line else False
    for c in f.columns:                       # one type per column, so the frame fits a parquet file
        if f[c].dtype == object:
            f[c] = f[c].map(lambda v: v if v is None or isinstance(v, str) or (isinstance(v, float) and np.isnan(v)) else str(v))
    _write(f, fpath)
    storage.atomic_write_text(kpath, json.dumps(key))
    print(f"audit frame rebuilt: {len(f)} verdicts in {time.monotonic() - t0:.0f}s", file=sys.stderr)
    return f


# ----------------------------------------------------------------------------------------------------- the tables

def _num(v) -> str:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "-"
    return f"{v:,.0f}" if isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, bool) else str(v)


def table(rows: list[dict], title: str | None = None) -> str:
    """Rows as fixed-width text: text columns to the left, numbers to the right, nothing an agent has to skip."""
    if not rows:
        return f"{(title or '').strip()}: nothing to show".lstrip(": ")
    cols = list(dict.fromkeys(k for r in rows for k in r))
    cells = [[_num(r.get(c)) for c in cols] for r in rows]
    text = [all(isinstance(r.get(c), str) or r.get(c) is None for r in rows) for c in cols]
    width = [max(len(c), *(len(x[i]) for x in cells)) for i, c in enumerate(cols)]
    line = lambda xs: "  ".join(x.ljust(w) if t else x.rjust(w) for x, w, t in zip(xs, width, text)).rstrip()
    return "\n".join([*([title] if title else []), line(cols), *(line(x) for x in cells)])


def stat(g: pd.DataFrame, y: str, split: str | None = None, market: bool = False, halves: tuple[str, str] = ("1st", "2nd")) -> dict | None:
    """One cell: n, mean, median, winners, sessions with a positive mean; halves and market direction on request."""
    x = pd.to_numeric(g[y], errors="coerce")
    g, x = g[x.notna()], x[x.notna()]
    if not len(x):
        return None
    by = x.groupby(g["session"]).mean()
    row = {"n": len(x), "mean": x.mean(), "med": x.median(), "win%": 100 * (x > 0).mean(), "sess+": f"{int((by > 0).sum())}/{len(by)}"}
    if y == "pnl_usd" or (y == "paper_bps" and "pnl_usd" in g):
        row["usd"] = pd.to_numeric(g["pnl_usd"], errors="coerce").sum()
    if split:
        row[halves[0]], row[halves[1]] = x[g["session"] <= split].mean(), x[g["session"] > split].mean()
    if market and "spy_bps" in g:
        up = pd.to_numeric(g["spy_bps"], errors="coerce") > 0
        row["spy_up"], row["spy_dn"] = x[up].mean(), x[~up].mean()
    return row


def select(f: pd.DataFrame, which: str = "settled", where: str | None = None, side: str | None = None,
           takes: bool | None = None, first_looks: bool = False, since: str | None = None, version: str | None = None,
           sandbox: bool = False) -> pd.DataFrame:
    """A slice of the frame. `settled` leaves out the rare verdict whose tradeable-entry replay is still running."""
    g = f if which == "all" else f[f["settled"] & (f["te_status"] != "open")] if which == "settled" else f[~f["settled"]]
    if sandbox:
        g = g[~g["vault"]]
    if side:
        g = g[g["direction"] == side]
    if takes is not None:
        g = g[g["take"] == takes]
    if first_looks:
        g = g[g["first_look"]]
    if since:
        g = g[g["session"] >= since]
    if version:
        g = g[g["version"] == version]
    return g.query(where, engine="python") if where else g


def cut(g: pd.DataFrame, by: list[str], y: str = "te_bps", min_n: int = 10, detail: bool = True, top: int = 40) -> list[dict]:
    """Group `g` by `by` and give each cell's stat. With `detail`, each cell is also split in two: at the lab's sandbox
    line when `g` has sessions on both sides of it (sbx / vault), otherwise into halves of its sessions (1st / 2nd)."""
    ses = sorted(g["session"].unique())
    split, halves = None, ("1st", "2nd")
    if detail and len(ses) > 3:
        split = ses[(len(ses) - 1) // 2]
        if "vault" in g and g["vault"].any() and not g["vault"].all():
            split, halves = g.loc[~g["vault"], "session"].max(), ("sbx", "vault")
    rows = []
    for key, x in g.groupby(by, dropna=True):
        s = stat(x, y, split, detail, halves)
        if s and s["n"] >= min_n:
            key = key if isinstance(key, tuple) else (key,)
            rows.append({**{b: str(k) for b, k in zip(by, key)}, **s})
    return rows[:top]


def _spearman(a: pd.Series, b: pd.Series) -> float:
    a, b = a.rank().to_numpy(), b.rank().to_numpy()
    return float("nan") if a.std() == 0 or b.std() == 0 else float(np.corrcoef(a, b)[0, 1])


def scan(g: pd.DataFrame, y: str = "te_bps", top: int = 12, min_n: int = 80) -> list[dict]:
    """Every numeric decision column ranked by how steadily it sorts `y` within a session."""
    sign = pd.Series(np.where(g["direction"] == "long", 1, -1), index=g.index)
    cols = {c: pd.to_numeric(g[c], errors="coerce") for c in g.columns
            if (dataset.ROLE.get(c) == "decision" or c.startswith("m_")) and c not in ("decision", "conviction")
            and pd.api.types.is_numeric_dtype(g[c]) and not pd.api.types.is_bool_dtype(g[c])}
    for c in ("ret_1d", "ret_5d", "ret_20d", "dist20_atr", "live_move_atr"):
        if c in cols:
            cols[f"{c}*side"] = cols[c] * sign
    yy = pd.to_numeric(g[y], errors="coerce")
    rows = []
    for c, x in cols.items():
        ok = x.notna() & yy.notna()
        if ok.sum() < min_n:
            continue
        per = [r for _, i in g[ok].groupby("session").groups.items() if len(i) >= 8 and x[i].nunique() > 2
               and not np.isnan(r := _spearman(x[i], yy[i]))]
        if len(per) < 4:
            continue
        per = np.array(per)
        third = pd.qcut(x[ok].rank(method="first"), 3, labels=["low", "mid", "high"])
        m = yy[ok].groupby(third, observed=True).mean()
        same = int((np.sign(per) == np.sign(per.mean())).sum())     # sessions that agree with the average direction
        rows.append({"column": c, "n": int(ok.sum()), "rho": round(float(per.mean()), 2), "agree": f"{same}/{len(per)}",
                     "t": round(float(per.mean() / (per.std(ddof=1) / np.sqrt(len(per)))), 1), "low": m["low"], "mid": m["mid"], "high": m["high"]})
    rows.sort(key=lambda r: -abs(r["t"]))
    return [{**r, "rho": f"{r['rho']:+.2f}", "t": f"{r['t']:+.1f}"} for r in rows[:top]]


# ------------------------------------------------------------------------------------------------------- the lake

def _remote(names: list[str]) -> dict:
    """When R2 last changed each feed's file (or the newest object under its prefix) and, for a one-file feed, the
    newest row in R2's copy: only its date column is read. Kept, so an audit asks once."""
    import pyarrow.fs as pafs
    import pyarrow.parquet as pq

    from .. import meridian

    fs, bucket = meridian._r2_fs()

    def day(t) -> str:
        if not t:
            return "missing"
        ts = pd.Timestamp(t)
        return (ts.tz_localize("UTC") if ts.tzinfo is None else ts).tz_convert(NY).strftime("%Y-%m-%d %H:%M")

    files = {}
    for n in names:
        if n in REMOTE:
            path = f"{bucket}/{REMOTE[n]}"
            files[n] = {"changed": day(fs.get_file_info(path).mtime)}
            try:
                col = next((c for c in DATE_COLS if c in pq.read_schema(path, filesystem=fs).names), None)
                newest = _newest_day(pq.read_table(path, columns=[col], filesystem=fs).to_pandas()[col]) if col else None
                files[n]["newest"] = str(newest) if newest else "-"
            except Exception:   # noqa: BLE001 - the change time alone still says something
                files[n]["newest"] = "?"
        elif n in REMOTE_PREFIX:
            infos = fs.get_file_info(pafs.FileSelector(f"{bucket}/{REMOTE_PREFIX[n]}", recursive=True, allow_not_found=True))
            times = [i.mtime for i in infos if i.type == pafs.FileType.File and i.mtime and not i.path.endswith("finra_si.parquet")]
            files[n] = {"changed": day(max(times)) if times else "missing"}
    doc = {"at": datetime.now(NY).isoformat(timespec="minutes"), "files": files}
    storage.atomic_write_text(_cache() / "lake_remote.json", json.dumps(doc))
    return doc


def _newest_day(col: pd.Series):
    """The latest day in a column of dates or timestamps: a timestamp with a zone is read in New York time, a plain
    date is taken as it stands (reading it as UTC midnight would move it back a day)."""
    try:
        v = pd.to_datetime(col, errors="coerce")
    except (ValueError, TypeError):       # mixed offsets
        v = pd.to_datetime(col, errors="coerce", utc=True)
    if not pd.api.types.is_datetime64_any_dtype(v):
        v = pd.to_datetime(col.astype(str), errors="coerce", utc=True)
    if v.dt.tz is not None:
        v = v.dt.tz_convert(NY)
    top = v.max()
    return None if pd.isna(top) else top.date()


def lake(remote: bool = False, now: datetime | None = None) -> tuple[list[dict], str]:
    """Each feed in the lake's local cache: its newest row and whether that is older than the feed should ever be.
    With `remote`, R2 is asked when each feed's file last changed; the answer is kept and shown until asked again."""
    import pyarrow.parquet as pq

    from .. import meridian

    now = now or datetime.now(NY)
    cdir = meridian.cache_dir()
    paths = sorted(cdir.glob("*.parquet")) if cdir.is_dir() else []
    kept = _cache() / "lake_remote.json"
    r2 = _remote([p.name for p in paths]) if remote else json.loads(kept.read_text()) if kept.exists() else None
    rows = []
    for p in paths:
        names = pq.ParquetFile(p).schema.names
        col = next((c for c in DATE_COLS if c in names), None)
        row = {"feed": p.name.removesuffix(".parquet"), "rows": pq.ParquetFile(p).metadata.num_rows, "newest_row": "-", "days": None, "state": "no date"}
        if col:
            newest = _newest_day(pq.read_table(p, columns=[col]).to_pandas()[col])
            if newest:
                days = (now.date() - newest).days
                row.update(newest_row=str(newest), days=days, state="STALE" if days > FEED_DAYS.get(p.name, FEED_DAYS_DEFAULT) else "ok")
        if r2:
            there = r2["files"].get(p.name) or {}
            row["r2_newest_row"], row["r2_changed"] = there.get("newest", "-"), there.get("changed", "-")
            if there.get("newest", "-") not in ("-", "?") and there["newest"] > row["newest_row"]:
                row["state"] = "BEHIND R2"                  # the lake has newer rows than the local copy: `fr lake sync`
        rows.append(row)
    meta = cdir / "_sync_meta.json"
    synced = json.loads(meta.read_text()).get("synced_at", "?")[:16] if meta.exists() else "never"
    note = (f"Local cache last synced {synced}. " + (f"R2 asked {r2['at'][:16]}: r2_newest_row is the newest row in the lake's own copy, r2_changed when the lake "
            "last rewrote the feed (New York time). BEHIND R2 only needs `fr lake sync`. A STALE feed whose r2_newest_row is as old is stale in "
            "the lake itself: rewritten since with nothing new if r2_changed is recent, no longer produced if it is not."
            if r2 else "Add --remote to ask R2 when each feed's file last changed."))
    return rows, note


# ---------------------------------------------------------------------------------------------------- the replays

def replays(f: pd.DataFrame, a: str | None = None, b: str | None = None, sandbox: bool = False) -> str:
    """Two saved judge replays on the passes they share, scored on te_bps. With one name: that replay against live."""
    root = Path(profiles.active().replays_path)
    line = sandbox_line() if sandbox else None
    if not a:
        rows = [{"replay": d.name, "passes": len(list((d / "passes").glob("*.json")))} for d in sorted(root.iterdir()) if (d / "passes").is_dir()]
        return table(rows, "SAVED REPLAYS (fr audit replays A [B])")
    out = dict(zip(zip(f["session"], f["pass"], f["name"], f["direction"]), pd.to_numeric(f["te_bps"], errors="coerce")))

    def arm(name: str) -> dict[str, set]:
        return {p.stem: {(v["session"], v["pass"], v["name"], v["direction"]) for v in json.loads(p.read_text())["proposals"] if v["decision"] == "take"}
                for p in sorted((root / name / "passes").glob("*.json")) if not line or p.stem[:10] <= line}

    A = arm(a)
    live = f[f["take"]]
    B = arm(b) if b else {k: set(zip(g["session"], g["pass"], g["name"], g["direction"])) for k, g in live.groupby(live["session"] + "-" + live["pass"])}
    other = b or "live"
    shared = sorted(set(A) & set(B)) if b else sorted(A)
    if not shared:
        return f"{a} and {other} share no passes" + (f" up to the sandbox line {line}" if line else "")
    ta, tb = set().union(*(A[p] for p in shared)), set().union(*(B.get(p, set()) for p in shared))
    rows = []
    for label, ks in ((a, ta), (other, tb), ("both", ta & tb), (f"only {a}", ta - tb), (f"only {other}", tb - ta)):
        x = pd.Series([out.get(k, np.nan) for k in ks], dtype=float).dropna()
        rows.append({"takes": label, "n": len(ks), "scored": len(x), "mean": x.mean() if len(x) else np.nan,
                     "med": x.median() if len(x) else np.nan, "win%": 100 * (x > 0).mean() if len(x) else np.nan})
    tot = lambda ks: float(np.nansum([out.get(k, np.nan) for k in ks])) if ks else 0.0
    d = np.array([tot(B.get(p, set())) - tot(A[p]) for p in shared])
    t = d.mean() / (d.std(ddof=1) / np.sqrt(len(d))) if len(d) > 1 and d.std(ddof=1) > 0 else float("nan")
    tail = (f"per pass, {other} minus {a}: {d.mean():+.0f} bp summed over takes; better in {int((d > 0).sum())}, worse in "
            f"{int((d < 0).sum())}, same in {int((d == 0).sum())} of {len(d)} passes; t {t:+.1f}.\nTwo runs of one unchanged judge have "
            "differed by several hundred bp a pass (compare two control runs to see it): treat |t| under 2 as no difference.")
    return table(rows, f"{a} vs {other} on {len(shared)} shared passes{' up to ' + line if line else ''} (te_bps)") + "\n" + tail


# ------------------------------------------------------------------------------------------------------ the report

def _headline(f: pd.DataFrame) -> dict:
    s, closed = f[f["settled"]], f[pd.to_numeric(f["paper_bps"], errors="coerce").notna()]
    t = s[s["take"]]
    return {"at": datetime.now(NY).isoformat(timespec="minutes"), "verdicts": len(f), "settled": len(s), "sessions": int(s["session"].nunique()),
            "settled_takes": len(t), "closed_trades": len(closed), "pnl_usd": round(float(pd.to_numeric(closed["pnl_usd"], errors="coerce").sum())),
            "take_te": round(float(t["te_bps"].mean()), 1) if len(t) else None,
            "pass_te": round(float(s[~s["take"]]["te_bps"].mean()), 1) if len(s) else None}


def _since_last(h: dict) -> str:
    """What moved since the last audit that saw a different record; this audit's headline is kept for the next one."""
    path = folder() / "history.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []
    last = next((x for x in reversed(lines) if x.get("settled") != h["settled"] or x.get("closed_trades") != h["closed_trades"]), None)
    if not (lines and all(lines[-1].get(k) == h[k] for k in h if k != "at")):
        with path.open("a") as fh:
            fh.write(json.dumps(h) + "\n")
    if not last:
        return "Since the last audit: no earlier audit saw a different record."
    d = lambda k: h[k] - last[k]
    return (f"Since the audit of {last['at'][:16]}: {d('settled'):+d} settled verdicts, {d('settled_takes'):+d} settled takes, "
            f"{d('closed_trades'):+d} closed trades, {d('pnl_usd'):+,d} dollars; takes {last['take_te']} -> {h['take_te']} bp, "
            f"passes {last['pass_te']} -> {h['pass_te']} bp.")


def report(f: pd.DataFrame, since: str | None = None, version: str | None = None, sandbox: bool = False) -> str:
    """The standard audit: every section an audit has needed so far, in about a hundred lines."""
    pick = lambda which: select(f, which, since=since, version=version, sandbox=sandbox)
    s, o, line = pick("settled"), pick("open"), sandbox_line()
    ses = sorted(s["session"].unique())
    out = [f"AUDIT {datetime.now(NY).isoformat(timespec='minutes')[:16]}  |  {len(s)} settled verdicts over {len(ses)} sessions "
           f"({ses[0] if ses else '-'} to {ses[-1] if ses else '-'}), {len(o)} open  |  by version: "
           + ", ".join(f"{k} {v}" for k, v in s["version"].value_counts().items()),
           ("Replay numbers are te_bps: default plan, tradeable entry, before costs. Cells under ~30, or positive in few of their "
            "sessions, are leads, not findings (`fr audit guide`)."),
           (f"Sandbox only: sessions to {line}. Nothing after the lab's line is shown." if sandbox else
            f"The lab's sandbox ends {line}; {int(s.loc[s['vault'], 'session'].nunique())} of these sessions are after it (the vault). A pattern "
            "found with them in view cannot then be tested on them: for anything headed to a rubric or screen experiment, find it with --sandbox."
            if line else ""),
           stale() or "", _since_last(_headline(f)) if not (since or version or sandbox) else ""]
    closed = pick("all")
    closed = closed[pd.to_numeric(closed["paper_bps"], errors="coerce").notna()]
    money = [{"real trades": "all closed", **r}] if (r := stat(closed, "paper_bps")) else []
    for col in ("pass", "direction", "exit", "version"):
        money += [{"real trades": f"{col}: {r[col]}", **{k: v for k, v in r.items() if k != col}} for r in cut(closed, [col], "paper_bps", 1, False)]
    out.append(table(money, "\n1. REAL MONEY (closed trades, after commissions)"))
    tp = []
    for label, g in (("all", s), ("long", s[s["direction"] == "long"]), ("short", s[s["direction"] == "short"])):
        for name, x in (("takes", g[g["take"]]), ("passes", g[~g["take"]])):
            if r := stat(x, "te_bps"):
                tp.append({"side": label, "verdicts": name, **r})
    out.append(table(tp, "\n2. TAKES AGAINST PASSES"))
    t = s[s["take"]]
    fills = [{"takes": f"{d} {'filled' if fl else 'unfilled'}", **(stat(x, "te_bps") or {}),
              "real_n": int(pd.to_numeric(x["paper_bps"], errors="coerce").notna().sum()), "real": pd.to_numeric(x["paper_bps"], errors="coerce").mean()}
             for (d, fl), x in t.groupby(["direction", "filled"])]
    out.append(table(fills, "\n3. TAKES BY SIDE AND FILL (the replay beside what the book made; unfilled takes made nothing)"))
    out.append(table(cut(t, ["pass", "direction"], "te_bps", 5, False), "\n4. TAKES BY PASS AND SIDE"))
    every = pick("all")
    at = every[every["take"]]
    why = at.loc[~at["filled"], "unfilled_reason"].fillna("not recorded").value_counts() if "unfilled_reason" in at else pd.Series(dtype=int)
    slip = closed.assign(slip=pd.to_numeric(closed["paper_bps"], errors="coerce") - closed["te_own_bps"])
    out.append(table([{"exit": k, "n": len(x), "slip": x["slip"].mean(), "med": x["slip"].median()} for k, x in slip[slip["slip"].notna()].groupby("exit")],
                     "\n5. EXECUTION (closed trades: what the book made minus its own plan replayed from a tradeable entry, bp)"))
    out.append(f"Takes so far: {int(at['filled'].sum())} filled, {int((~at['filled']).sum())} not"
               + (" (" + ", ".join(f"{k} {v}" for k, v in why.items()) + ")." if len(why) else "."))
    out.append(table(cut(s, ["route", "direction"], "te_bps", 15), "\n6. ALL VERDICTS BY ROUTE AND SIDE (sbx/vault: either side of the lab's line; spy_up/dn: SPY over the hold)"))
    for d in ("long", "short"):
        out.append(table(scan(s[(s["direction"] == d) & s["first_look"]], top=6),
                         f"\n7. COLUMNS THAT SORT {d.upper()}S (rank correlation within a session; agree: sessions with the average's sign)"))
    stocks = s[(s["kind"] == "stock") & s["first_look"]]
    out.append(table(cut(stocks, ["direction", "fcf"], "te_bps", 10), "\n8. MERIDIAN: free cash flow by side (stocks)"))
    bad = [r for r in lake()[0] if r["state"] == "STALE"]
    out.append("Lake feeds stale: " + (", ".join(f"{r['feed']} (newest row {r['newest_row']})" for r in bad) or "none") + ".  `fr audit lake` for all feeds.")
    if len(o):
        o = o.assign(age_b=np.where(o["age"] >= 3, "3+ sessions", "1-2 sessions"))
        out.append(table(cut(o, ["age_b", "version", "decision"], "te_bps", 1, False), "\n9. OPEN VERDICTS SO FAR (age counts the verdict's own session)"))
        ot = o[o["take"]].sort_values("te_bps")
        out.append(table([{"id": r["id"], "pass": r["pass"], "name": str(r["name"])[:14], "side": r["direction"], "fill": r.get("fill_status") or "-",
                           "trade": r.get("trade_state") or "-", "so_far": r["te_bps"], "usd": pd.to_numeric(r.get("pnl_usd"), errors="coerce")}
                          for _, r in ot.iterrows()][:40],
                         "\n10. OPEN TAKES (so_far: default plan from a tradeable entry; usd: the book's own result, closed or at its last mark)"))
    out.append("\nDrill down: fr audit cut COL.. | scan | list | show ID | lake | replays | columns   (filters: --side --takes --where --since --version --sandbox)")
    return "\n".join(x for x in out if x and not x.endswith(": nothing to show"))


def show(f: pd.DataFrame, vid: str) -> str:
    """One verdict: every column that holds something, a line per role."""
    hit = f[f["id"] == vid]
    if not len(hit):
        return f"no verdict {vid}"
    r, groups = hit.iloc[0], {}
    for c in f.columns:
        v = r[c]
        if c == "te_path" or v is None or (isinstance(v, float) and np.isnan(v)):
            continue
        v = f"{v:,.4g}" if isinstance(v, (float, np.floating)) else str(v)
        groups.setdefault(dataset.ROLE.get(c, "audit"), []).append(f"{c}={v[:240]}")
    return "\n".join(f"[{role}] " + " | ".join(vals) for role, vals in groups.items())


GUIDE = """HOW TO AUDIT ASSAY'S VERDICTS (for an agent; this is the whole method)

1. Run `uv run fr audit`. It prints the standard report (about a hundred lines) from a cache in a second or two.
   Do not open journal/dataset/*.csv, columns.csv, learn.py or the lake's parquet files first, and do not write pandas
   scripts: the report and the drill-downs below already hold what those would give you. If the report says the
   dataset is stale, run `uv run fr audit --refresh` instead.
2. Drill down only where the report raises a question (each answer is a small table):
     fr audit cut COL [COL...]    any grouping: `cut setup direction --min-n 15`, `cut fcf --side short`
     fr audit scan --side short   every numeric column ranked by how steadily it sorts results within a session
     fr audit list --where "take and not settled" --cols id,name,direction,te_bps,pnl_usd --sort te_bps
                                  rows themselves, from every verdict unless --set says otherwise
     fr audit show 2026-12-04-P28 one verdict, every filled column
     fr audit lake [--remote]     Meridian feeds: newest row, stale or not (--remote asks R2 when each file changed)
     fr audit replays [A [B]]     saved judge replays on shared passes (one name: against the live judge)
     fr audit columns [TEXT]      what columns exist, how full they are, what they mean
   Filters on cut, scan and list: --set settled|open|all (cut and scan start from settled), --side, --takes/--passes, --first-looks, --since DATE,
   --version v9, --sandbox, --where "<pandas query>", --y te|own|real|mark|usd|<column>.
3. What the numbers mean:
     te_bps      default plan from a tradeable entry, before costs: a night verdict enters at the next regular open
                 (its night mark is an after-hours price the book has never filled at), any other at its pass's mark,
                 and a verdict the book could not have entered is left out. Open verdicts show the result so far.
     own         the judge's own legs and plan from the same entry.   mark: the dataset's default_plan_bps.
     real, usd   what the paper book made on closed trades, after commissions.
     sess+       sessions in which the cell's mean was positive, of the sessions it appears in.
     sbx / vault the cell either side of the lab's sandbox line (1st / 2nd: halves, when all of it is on one side).
     spy_up / spy_dn   the cell when SPY rose or fell over the hold.
     m_*, fcf    Meridian fundamentals as of the verdict's recorded_at (never later data).
4. How to read it:
     - Sessions are the sample, not verdicts: a few hundred verdicts over 14 sessions is about three market stretches.
     - A cell with n under ~30, or positive in under two thirds of its sessions, is a lead. Say so.
     - A cell that flips between sbx and vault, or between spy_up and spy_dn, is market exposure, not selection.
     - With dozens of columns scanned, a few |t| > 2 come by chance. Trust what holds on both sides of the line.
     - Takes that never filled are in the replay and not in the money. Show both (section 3).
     - Section 5's slip is what execution cost against the plan on paper: a stop that fills past its level, an
       entry worse than the open. It is not in any replay number.
     - Results belong to a judge: pre-v5 to v7 are single judges, v8 on is the three-ballot jury. Do not pool them
       when the question is what the current judge can do (--version).
     - The vault: sessions after the lab's line are its holdout. If a finding is going to become a rubric or screen
       experiment, find it with --sandbox, then look at the rest once as a check, and say that you did.
5. Report back in this order: what changed since the last audit, the headline, then at most five findings, each with
   its n, its sessions and one sentence on how far to trust it. Leave out what the report shows unchanged.
6. The small-cap book has its own record: `uv run fr --profile smallcap audit`.
7. If a question needs something these commands cannot give, add it to paper/audit.py (a column in derive(), a
   section or a command, with a test) instead of a one-off script, so the next audit has it for nothing.
"""


def columns(f: pd.DataFrame, text: str | None = None) -> list[dict]:
    meaning = {c: m for c, _, m in dataset.COLUMNS} | DERIVED
    s = f[f["settled"]]
    rows = [{"column": c, "role": dataset.ROLE.get(c, "audit"), "settled_filled": int(s[c].notna().sum()), "meaning": str(meaning.get(c, ""))[:90]}
            for c in f.columns if c != "te_path"]
    return [r for r in rows if not text or text.lower() in (r["column"] + " " + r["meaning"]).lower()]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="fr audit", description="Audit the verdict table from a cache. `fr audit guide` explains the method.")
    p.add_argument("cmd", nargs="?", default="report", choices=["report", "cut", "scan", "list", "show", "lake", "replays", "columns", "guide"])
    p.add_argument("args", nargs="*", help="cut: columns to group by; show: a verdict id; replays: one or two replay names; columns: text to find")
    p.add_argument("--refresh", action="store_true", help="rebuild journal/dataset first, as the daily job does (`fr paper dataset`)")
    p.add_argument("--rebuild", action="store_true", help="recompute every cache")
    p.add_argument("--sandbox", action="store_true", help="only sessions up to the lab's sandbox line (always on in a department's run)")
    p.add_argument("--set", dest="which", choices=["settled", "open", "all"], default=None)
    p.add_argument("--where", help='a pandas query, e.g. "route == \'earnings\' and m_fcf_yield < 0"')
    p.add_argument("--side", choices=["long", "short"])
    p.add_argument("--takes", action="store_true")
    p.add_argument("--passes", action="store_true")
    p.add_argument("--first-looks", action="store_true", help="leave out verdicts that repeat one of the last three sessions")
    p.add_argument("--since", help="sessions from this date on")
    p.add_argument("--version", help="one system version, e.g. v9")
    p.add_argument("--y", default="te", help="outcome: te (default), own, real, mark, usd, or any column")
    p.add_argument("--min-n", type=int, default=10)
    p.add_argument("--top", type=int, default=40)
    p.add_argument("--cols", help="list: columns to show, comma-separated")
    p.add_argument("--sort", help="list: column to sort by (prefix - for descending)")
    p.add_argument("--remote", action="store_true", help="lake: ask R2 when each feed's file last changed")
    a = p.parse_args(argv)
    if a.cmd == "guide":
        return print(GUIDE)
    if a.cmd == "lake":
        rows, note = lake(a.remote)
        return print(table(rows, "MERIDIAN FEEDS (local cache; days since the newest row)") + "\n" + note)
    if a.refresh:
        dataset.build()
    sandbox = a.sandbox or sandbox_only()
    f = build(a.rebuild)
    y = OUTCOMES.get(a.y, a.y)
    takes = True if a.takes else False if a.passes else None
    if a.cmd == "report":
        print(report(f, a.since, a.version, sandbox))
    elif a.cmd == "columns":
        print(table(columns(f, a.args[0] if a.args else None)))
    elif a.cmd == "show":
        print(show(f[~f["vault"]] if sandbox else f, a.args[0]) if a.args else "name a verdict id, e.g. 2026-12-04-P28")
    elif a.cmd == "replays":
        print(replays(f, *a.args[:2], sandbox=sandbox))
    else:
        which = a.which or ("all" if a.cmd == "list" or y in ("paper_bps", "pnl_usd") else "settled")   # a list hides nothing by default
        g = select(f, which, a.where, a.side, takes, a.first_looks, a.since, a.version, sandbox)
        head = f"{a.cmd} on {len(g)} {which} verdicts{' (sandbox only)' if sandbox else ''}, outcome {y}"
        if a.cmd == "cut":
            print(table(cut(g, a.args or ["direction"], y, a.min_n, True, a.top), head))
        elif a.cmd == "scan":
            print(table(scan(g, y, min(a.top, 25), max(a.min_n, 40)), head))
        else:
            cols = a.cols.split(",") if a.cols else ["id", "pass", "name", "direction", "decision", "route", "te_bps", "paper_bps", "pnl_usd"]
            if a.sort:
                g = g.sort_values(a.sort.lstrip("-"), ascending=not a.sort.startswith("-"))
            print(table([{c: (r[c] if not isinstance(r[c], str) else r[c][:28]) for c in cols} for _, r in g.head(a.top).iterrows()], head))


if __name__ == "__main__":
    main()
