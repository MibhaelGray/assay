import argparse
import asyncio
import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import bars, drawdown, journal, profiles
from .config import NY
from .universe import bar_universe


def _today() -> date:
    return datetime.now(NY).date()


def _trading_day(full: bool = False, half: bool = False, closing: bool = False, now: datetime | None = None) -> bool:
    """`fr trading-day`: a trading day, with `full` not a half day, with `half` only a half day, and with `closing`
    now within the 30 minutes before today's close. The close job is started at 15:41/15:46 and 12:41/12:46 ET; this
    lets the one that fits run."""
    now = now or datetime.now(NY)
    today = now.date()
    if not journal.is_trading_day(today) or (full and journal.is_half_day(today)) or (half and not journal.is_half_day(today)):
        return False
    if closing:
        close = datetime.combine(today, journal.close_time(today), NY)
        return close - timedelta(minutes=30) <= now < close
    return True


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stderr)
    # ib_async logs every API error itself; the paper broker and gateway code report the ones that matter.
    logging.getLogger("ib_async").setLevel(logging.ERROR)
    logging.getLogger("ib_async.wrapper").setLevel(logging.CRITICAL)
    p = argparse.ArgumentParser(prog="fr")
    p.add_argument("--profile", choices=sorted(profiles.PROFILES), default=None,
                   help="book profile: swing (default, live paper book) or smallcap ($250M-$2.5B shadow-scored book)")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("bars", help="pull daily adjusted bars")
    c.add_argument("--duration", default="5y")
    c.add_argument("--symbols")
    c.add_argument("--pending", action="store_true",
                   help="only names outside the standard universe: the paper book's legs and the basket watchlist")
    c.add_argument("--intraday", type=int, metavar="DAYS", default=None,
                   help="5-minute bars of the last DAYS sessions (at most 59) for every verdict still being scored, "
                        "so its stop is replayed on the order job's 10-minute checks")

    c = sub.add_parser("brief", help="build the nightly brief from stored data")
    c.add_argument("--as-of", default=None)

    c = sub.add_parser("trading-day", help="exit 0 if today is an NYSE trading day, else 1")
    c.add_argument("--full", action="store_true", help="and not a half day (the midday pass)")
    c.add_argument("--half", action="store_true", help="and today IS a half day (1:00 PM ET close)")
    c.add_argument("--closing", action="store_true",
                   help="and now is in the close job's window, the 30 minutes before today's close (4:00 PM or 1:00 PM ET)")
    c.add_argument("--tomorrow", action="store_true",
                   help="exit 0 if tomorrow (New York) is a trading day: the night pass runs only the evening before a session")
    c = sub.add_parser("market", help="write tonight's market rows for the dashboard from the brief")
    c.add_argument("--as-of", default=None)
    c.add_argument("--out", type=Path, default=Path("market.json"))

    c = sub.add_parser("serve", help="serve the local dashboard with a working Refresh button")
    c.add_argument("--port", type=int, default=8765)

    sub.add_parser("earnings", help="refresh the earnings dates for the radar, from Yahoo Finance")
    c = sub.add_parser("caps", help="refresh the market value of every stock in the universe, about monthly (caps.py)")
    c.add_argument("--past", action="store_true", help="instead, look up the value on its own day of every stock verdict recorded without one")
    c.add_argument("--meridian", action="store_true", help="prefer exact daily Sharadar market caps from Meridian cache (DAILY.parquet)")
    c = sub.add_parser("smallmid", help="rebuild the small/mid tier of the universe (smallmid.py); shows what would change")
    c.add_argument("--write", action="store_true", help="write smallmid_stocks.json and pull bar history for the names added")
    c = sub.add_parser("smallcap", help="rebuild the dedicated small-cap universe ($250M-$2.5B, $5M+ ADV; smallcap.py)")
    c.add_argument("--write", action="store_true", help="write smallcap_stocks.json and pull 5y daily bars for newly added symbols")
    c = sub.add_parser("baskets", help="check: do the themed baskets' members move together beyond their hedge? (basket_check.py)")
    c.add_argument("action", choices=["check"])
    c.add_argument("--json", action="store_true")
    c = sub.add_parser("screen", help="check every name, basket and factor pair against the setups; write the shortlist")
    c.add_argument("--live", choices=["night", "late", "late2", "late3", "late4", "morning", "midday"], default=None,
                   help="the screen for one of the three daily passes, on the latest prices (after-hours, pre-market or the session so far)")

    c = sub.add_parser("paper", help="paper-trading jobs on the IBKR paper account (see paper/__init__.py)")
    c.add_argument("--execute", action="store_true",
                   help="a job that sends orders only looks when it is run by hand: it prints what it would send "
                        "and sends nothing. This makes it count, as the scheduled job does")
    c.add_argument("job", choices=["enter", "close", "sync", "status", "report", "halt", "resume", "preflight",
                                   "propose", "postmortem", "desk", "learn", "hedges", "side", "options", "holds", "depth", "packet",
                                   "judge", "dataset"])
    c.add_argument("args", nargs="*", help="propose, postmortem: the draft JSON file; hedges: the symbols on one side; "
                                           "side: `report` to score the side facts instead of pulling them; "
                                           "preflight: optional label (e.g. 'Night pass'); packet: pass slot (night/morning/midday)")
    c.add_argument("--no-quotes", action="store_true", help="preflight: check gateway connectivity only, skip the 10197 quote check")
    c.add_argument("--flatten", action="store_true", help="close: exit every open trade at today's close")
    c.add_argument("--reason", default="", help="halt: why, kept in the HALT file")
    c.add_argument("--book", choices=["swing"],
                   help="resume: lift the book's 10%% pause (drawdown.py) instead of the HALT file")
    c = sub.add_parser("edgar", help="SEC EDGAR filings: read primary docs, backfill history, and run event studies (edgar.py)")
    esub = c.add_subparsers(dest="edgar_cmd", required=True)
    er = esub.add_parser("read", help="fetch and extract readable text from a sec.gov filing URL")
    er.add_argument("url", help="https://www.sec.gov/... filing URL")
    er.add_argument("--max-chars", type=int, default=14_000, help="character cap on extracted plain text")
    eb = esub.add_parser("backfill", help="backfill historical SEC EDGAR filings (8-K, 6-K, 13D, NT, Form 4) across a date range")
    eb.add_argument("--start", required=True, help="start date YYYY-MM-DD")
    eb.add_argument("--end", default=None, help="end date YYYY-MM-DD (default: today)")
    eb.add_argument("--chunk-days", type=int, default=7, help="EFTS query window size in days (default: 7)")
    eb.add_argument("--no-form4", action="store_true", help="skip Form 4 XML parsing (much faster; 8-K/6-K/13D/NT only)")
    eb.add_argument("--max-form4", type=int, default=250, help="max uncached Form 4 XML fetches per chunk (default: 250)")
    eb.add_argument("--out", type=Path, default=None, help="output backfill JSON path")
    es = esub.add_parser("study", help="score a backfilled EDGAR corpus against forward 1d/3d/5d/10d SPY-hedged returns")
    es.add_argument("--file", type=Path, default=None, help="backfill JSON path (default: latest under data/edgar/backfill/)")
    es.add_argument("--json", action="store_true", help="print machine-readable JSON")

    c = sub.add_parser("lake", help="Meridian R2 data lake: sync local PIT cache, inspect symbols, and run survivorship-free swing studies")
    lsub = c.add_subparsers(dest="lake_cmd", required=True)
    lsub.add_parser("status", help="show Meridian R2 configuration and local cache freshness")
    lsy = lsub.add_parser("sync", help="sync hot Meridian feeds (and optionally 5y Sharadar backtest slices) to local disk")
    lsy.add_argument("--backtest", action="store_true", help="also sync multi-year survivorship-free Sharadar SEP/SFP/DAILY/SF1/ACTIONS slices")
    lsy.add_argument("--start", default="2022-01-01", help="backtest start date YYYY-MM-DD (default: 2022-01-01)")
    lin = lsub.add_parser("inspect", help="inspect strictly point-in-time Meridian data for one symbol")
    lin.add_argument("symbol", help="ticker symbol")
    lin.add_argument("--as-of", default=None, help="point-in-time cutoff YYYY-MM-DD or ISO timestamp (default: now)")
    lin.add_argument("--json", action="store_true", help="print machine-readable JSON")
    lst = lsub.add_parser("study", help="run survivorship-free 1–5 session swing quant study across Normal and Small-Cap books")
    lst.add_argument("--start", default="2022-01-01", help="study start date YYYY-MM-DD (default: 2022-01-01)")
    lst.add_argument("--oos-split", default="2025-01-01", help="train/OOS cutoff YYYY-MM-DD (default: 2025-01-01)")
    lst.add_argument("--json", action="store_true", help="print machine-readable JSON")

    c = sub.add_parser("features", help="point-in-time intraday 5m & daily microstructure feature store and IC study (paper/features.py)")
    fsub = c.add_subparsers(dest="feat_cmd", required=True)
    fb = fsub.add_parser("build", help="extract point-in-time microstructure features for all frozen live screens")
    fb.add_argument("--journal", action="store_true", help="write into journal/features/ instead of data/features/")
    fs = fsub.add_parser("study", help="measure standalone Spearman IC & quartile spreads against settled 5m-bar outcomes")
    fs.add_argument("--journal", action="store_true", help="read/write under journal/features/ instead of data/features/")
    fs.add_argument("--json", action="store_true", help="print machine-readable JSON")
    c = sub.add_parser("pass", help="run one of the swing book's research passes as a background job (see passes.py)")
    c.add_argument("name", choices=["night", "late", "morning", "midday"])
    c.add_argument("--shadow", action="store_true", help="a trial run: work on a copy of the journal with orders off")
    c = sub.add_parser("x", help="posts from the accounts the owner follows on X, read by a plain script (xfeed.py)")
    c.add_argument("job", choices=["login", "pull", "audit-login", "audit"])
    c.add_argument("--hours", type=float, default=None, help="pull: read this far back instead of to the last stored post")
    c.add_argument("--show", action="store_true", help="pull: run Chrome in a window you can watch")
    c.add_argument("--limit", type=int, default=50, help="audit: profiles to read this run (0 = no cap)")
    c.add_argument("--per", type=int, default=100, help="audit: highlights to keep per profile (the 5 newest are always kept)")
    c.add_argument("--pause", type=float, default=18.0, help="audit: seconds between profiles (X's guest limit is 50 timeline reads per 15 minutes)")
    c.add_argument("--days", type=float, default=3.0, help="audit: skip profiles read this recently")
    c.add_argument("--handles", type=Path, default=None, help="audit: a file of handles (default: following.csv)")
    c = sub.add_parser("watch", help="the watchdog: phone alerts when a pass, a job or the paper gateway breaks (watch.py)")
    c.add_argument("--test", action="store_true", help="send one test alert and stop")
    c.add_argument("--telegram-chats", action="store_true", help="list the chats that messaged the Telegram bot, to find FR_TELEGRAM_CHAT")
    c = sub.add_parser("ops", help="ops health check, pre-PR boundary guardrails, log rotation, and ops notifications (ops.py)")
    c.add_argument("action", choices=["check", "guard", "notify", "rotate-logs"])
    c.add_argument("args", nargs="*", help="notify: <title> <message>")
    c.add_argument("--days", type=int, default=2, help="check: look back this many days in launchd logs")
    c.add_argument("--tests", action="store_true", help="check: also run the unit test suite")
    c.add_argument("--base", default="origin/main", help="guard: git ref to diff against (default: origin/main)")
    c.add_argument("--max-lines", type=int, default=250, help="guard: max added+removed lines allowed in an ops PR")
    c.add_argument("--allow-screen", action="store_true", help="guard: permit changes to screen/universe/packet code")
    c.add_argument("--max-mb", type=float, default=10.0, help="rotate-logs: rotate *.log files at or above this size in MB (default: 10)")
    c.add_argument("--keep", type=int, default=2, help="rotate-logs: gzipped archive generations to keep per log (default: 2)")
    c.add_argument("--json", action="store_true", help="print machine-readable JSON")
    c = sub.add_parser("org", help="the organisation that runs Assay day to day: departments, budgets and code gates (org.py)")
    c.add_argument("org_args", nargs=argparse.REMAINDER)
    c = sub.add_parser("quotes", help="current prices from Yahoo for stocks, ETFs, indexes (VIX, TNX) and futures (ES=F, CL=F)")
    c.add_argument("names", nargs="+")
    c = sub.add_parser("dashboard", help="build a local copy of the dashboard (dashboard/local.html) and open it")
    c.add_argument("--as-of", default=None, help="brief date for tonight's market rows (default: the latest brief)")
    c.add_argument("--out", type=Path, default=None)
    c.add_argument("--no-open", action="store_true", help="build without opening it in the browser")
    c = sub.add_parser("publish", help="put a fresh copy of the dashboard on the public GitHub site")
    c.add_argument("--pull", action="store_true", help="first pull today's prices and the paper account, as the local Refresh button does")
    c.add_argument("--force", action="store_true", help="push even if the page hasn't changed")

    sub.add_parser("audit", add_help=False,
                   help="audit the verdict table from a cache: one compact report, then drill-downs. Start with `fr audit guide` (paper/audit.py)")
    c = sub.add_parser("replay", help="offline judge replay & paired A/B harness on frozen pass dossiers (paper/replay.py)")
    rsub = c.add_subparsers(dest="replay_cmd", required=True)
    rsub.add_parser("list", help="list replayable frozen passes and saved replay experiments")
    rd = rsub.add_parser("dossier", help="inspect the frozen point-in-time dossier for one pass")
    rd.add_argument("session", help="session date YYYY-MM-DD")
    rd.add_argument("slot", help="pass slot: night, morning, midday, late, late2")
    rd.add_argument("--side", action="store_true", help="include frozen pre-open side facts")
    rd.add_argument("--micro", action="store_true", help="include 1-line point-in-time intraday microstructure summary")
    rd.add_argument("--regime", action="store_true", help="include 1-line point-in-time 5y-validated technical regime summary")
    rd.add_argument("--no-market", dest="market", action="store_false", default=True, help="strip the frozen market research agent essay")
    rd.add_argument("--market-tape", action="store_true", help="include compact point-in-time macro & 11-sector ETF scorecard")
    rd.add_argument("--peer", action="store_true", help="include 1-line point-in-time stock vs hedge ETF relative run")
    rd.add_argument("--edgar", action="store_true", help="include 1-line point-in-time structured SEC filings (last 14d)")
    rd.add_argument("--options", action="store_true", help="include 1-line point-in-time options IV, skew & unusual flow")
    rd.add_argument("--meridian", action="store_true", help="include point-in-time Meridian SEC financials, dilution & FRED credit regime")
    rd.add_argument("--shuffle", action="store_true", help="shuffle candidate presentation order")
    rd.add_argument("--meta-only", action="store_true", help="print dossier metadata only")
    rr = rsub.add_parser("run", help="run (or resume) an offline judge replay experiment in parallel")
    rr.add_argument("name", help="experiment name (saved under data/replays/<name>/)")
    rr.add_argument("--variant", default="v6", help="built-in rubric: v6, calibrated, side_facts, debate")
    rr.add_argument("--prompt-file", type=Path, default=None, help="custom rubric markdown file (overrides --variant)")
    rr.add_argument("--model", default=None, help="judge model (default: claude-sonnet-5-5)")
    rr.add_argument("--effort", default=None, help="judge effort: low, medium, high (default: medium)")
    rr.add_argument("--passes", dest="passes_spec", default="settled",
                    help="passes to replay: settled, canary, all, pre-v5, v5, v6, or comma-separated keys/sessions")
    rr.add_argument("--workers", type=int, default=None, help="parallel pass workers (default: 12, or 19 with --fast)")
    rr.add_argument("--fast", action="store_true",
                    help="10x-faster preset: --compact + --single-report + 2400ch cap + 19 workers + effort=medium")
    rr.add_argument("--compact", action="store_true",
                    help="omit verbose pass_case essays on rejected candidates (full reasoning kept on takes)")
    rr.add_argument("--single-report", action="store_true",
                    help="keep only the single richest research report per candidate (eliminates 2x agent duplication)")
    rr.add_argument("--max-report-chars", type=int, default=None, help="max research chars per candidate")
    rr.add_argument("--side", action="store_true", default=None, help="force-include frozen pre-open side facts")
    rr.add_argument("--no-side", dest="side", action="store_false", help="force-exclude side facts")
    rr.add_argument("--micro", action="store_true", help="include 1-line point-in-time intraday microstructure summary")
    rr.add_argument("--regime", action="store_true", help="include 1-line point-in-time 5y-validated technical regime summary")
    rr.add_argument("--no-market", dest="market", action="store_false", default=True, help="strip the frozen market research agent essay")
    rr.add_argument("--market-tape", action="store_true", help="include compact point-in-time macro & 11-sector ETF scorecard")
    rr.add_argument("--peer", action="store_true", help="include 1-line point-in-time stock vs hedge ETF relative run")
    rr.add_argument("--edgar", action="store_true", help="include 1-line point-in-time structured SEC filings (last 14d)")
    rr.add_argument("--options", action="store_true", help="include 1-line point-in-time options IV, skew & unusual flow")
    rr.add_argument("--meridian", action="store_true", help="include point-in-time Meridian SEC financials, dilution & FRED credit regime")
    rr.add_argument("--chunk-size", type=int, default=None, help="enable 2-stage Map-Reduce judging in chunks of K candidates (e.g. 1 or 5)")
    rr.add_argument("--stage2-model", default=None, help="override Stage-2 PM model when --chunk-size is set (e.g. claude-fable-5-2)")
    rr.add_argument("--stage2-effort", default=None, help="override Stage-2 PM effort when --chunk-size is set (e.g. high)")
    rr.add_argument("--shuffle", action="store_true", help="shuffle candidate order in the dossier")
    rr.add_argument("--since", default=None, help="only replay passes strictly after YYYY-MM-DD (e.g. a new model's knowledge cutoff)")
    rr.add_argument("--hypothesis", default="", help="short note recording what this experiment tests (saved in meta.json & registry)")
    rr.add_argument("--limit", type=int, default=None, help="cap number of passes to replay")
    rr.add_argument("--force", action="store_true", help="re-run passes even if already saved")
    rw = rsub.add_parser("sweep", help="run multiple name:variant arms in pass-major order to maximize prompt-cache hits")
    rw.add_argument("arms", nargs="+", help="arms formatted as <exp_name>:<variant_or_prompt_file> (e.g. base:v6 cal:calibrated)")
    rw.add_argument("--model", default=None, help="judge model (default: claude-sonnet-5-5)")
    rw.add_argument("--effort", default=None, help="judge effort (default: medium)")
    rw.add_argument("--passes", dest="passes_spec", default="settled", help="passes to replay: settled, canary, all, etc.")
    rw.add_argument("--workers", type=int, default=None, help="parallel workers (default: 19 in --fast, else 12)")
    rw.add_argument("--full", action="store_true", help="disable fast preset (use full pass_case essays + multi-report dossiers)")
    rw.add_argument("--side", action="store_true", default=None, help="force-include side facts on all arms")
    rw.add_argument("--no-side", dest="side", action="store_false", help="force-exclude side facts on all arms")
    rw.add_argument("--micro", action="store_true", help="include 1-line point-in-time intraday microstructure summary on all arms")
    rw.add_argument("--regime", action="store_true", help="include 1-line point-in-time 5y-validated technical regime summary on all arms")
    rw.add_argument("--no-market", dest="market", action="store_false", default=True, help="strip the frozen market research agent essay on all arms")
    rw.add_argument("--market-tape", action="store_true", help="include compact point-in-time macro & 11-sector ETF scorecard on all arms")
    rw.add_argument("--peer", action="store_true", help="include 1-line point-in-time stock vs hedge ETF relative run on all arms")
    rw.add_argument("--edgar", action="store_true", help="include 1-line point-in-time structured SEC filings (last 14d) on all arms")
    rw.add_argument("--meridian", action="store_true", help="include point-in-time Meridian SEC financials, dilution & FRED credit regime on all arms")
    rw.add_argument("--shuffle", action="store_true", help="shuffle candidate order")
    rw.add_argument("--since", default=None, help="only replay passes strictly after YYYY-MM-DD")
    rw.add_argument("--limit", type=int, default=None, help="cap number of passes")
    rw.add_argument("--force", action="store_true", help="re-run passes even if already saved")
    rs = rsub.add_parser("score", help="score a replay experiment and compare paired A/B against live or another replay")
    rs.add_argument("name", help="experiment name under data/replays/<name>/")
    rs.add_argument("--compare", default="live", help="baseline to compare against: 'live', another replay name, or 'none'")
    rs.add_argument("--split", default=None, help="optional train/holdout cutoff session YYYY-MM-DD")
    rs.add_argument("--all-so-far", action="store_true", help="include open verdicts marked to latest prices")
    rs.add_argument("--json", action="store_true", help="print machine-readable JSON")
    rb = rsub.add_parser("board", help="rebuild structured registry.json, registry.csv, LEADERBOARD.md, and per-exp scorecards")
    rb.add_argument("--baseline", default="sonnet_v6", help="reference replay experiment for paired A/B deltas (default: sonnet_v6)")
    rb.add_argument("--split", default="2026-11-20", help="train/holdout cutoff session YYYY-MM-DD (default: 2026-11-20)")
    rb.add_argument("--min-passes", type=int, default=5, help="minimum completed passes to include on leaderboard (default: 5)")
    rb.add_argument("--json", action="store_true", help="print registry JSON instead of markdown leaderboard")
    rl = rsub.add_parser("lab", help="autonomous Sonnet 5.5 replay lab + locked holdout vault (paper/lab.py)")
    rlsub = rl.add_subparsers(dest="lab_cmd", required=True)
    rlsub.add_parser("status", help="show sandbox champion, queue count, and locked holdout vault status")
    rla = rlsub.add_parser("add", help="enqueue a hypothesis for the autonomous replay lab")
    rla.add_argument("name", help="unique experiment name")
    rla.add_argument("--variant", default="calibrated", help="built-in rubric (default: calibrated)")
    rla.add_argument("--prompt-file", default=None, help="optional custom rubric markdown path")
    rla.add_argument("--micro", action="store_true", help="include 1-line intraday microstructure")
    rla.add_argument("--regime", action="store_true", help="include 1-line 5y-validated technical regime")
    rla.add_argument("--side", action="store_true", help="include frozen pre-open side facts")
    rla.add_argument("--no-market", dest="market", action="store_false", default=True, help="strip the frozen market research agent essay")
    rla.add_argument("--market-tape", action="store_true", help="include compact point-in-time macro & 11-sector ETF scorecard")
    rla.add_argument("--peer", action="store_true", help="include 1-line point-in-time stock vs hedge ETF relative run")
    rla.add_argument("--edgar", action="store_true", help="include 1-line point-in-time structured SEC filings (last 14d)")
    rla.add_argument("--options", action="store_true", help="include 1-line point-in-time options IV, skew & unusual flow")
    rla.add_argument("--meridian", action="store_true", help="include point-in-time Meridian SEC financials, dilution & FRED credit regime")
    rla.add_argument("--chunk-size", type=int, default=None, help="enable 2-stage Map-Reduce judging in chunks of K candidates")
    rla.add_argument("--stage2-model", default=None, help="optional Stage-2 PM model (e.g. claude-fable-5-2)")
    rla.add_argument("--stage2-effort", default=None, help="optional Stage-2 PM effort (e.g. high)")
    rla.add_argument("--effort", default="medium", help="Sonnet reasoning effort (default: medium)")
    rla.add_argument("--hypothesis", default="", help="short hypothesis note")
    rlc = rlsub.add_parser("cycle", help="run a budget-capped Canary -> Full Sandbox -> Auto-Shuffle cycle (Sonnet 5.5 only)")
    rlc.add_argument("--budget", type=float, default=None, help="hard USD cap for this cycle (default: $18)")
    rlc.add_argument("--max-items", type=int, default=5, help="max queued hypotheses to process (default: 5)")
    rle = rlsub.add_parser("errors", help="show worst losing takes and biggest missed winners for error-driven mutations")
    rle.add_argument("name", help="experiment name to inspect")
    rle.add_argument("--top", type=int, default=8, help="items per bucket (default: 8)")
    rlv = rlsub.add_parser("vault", help="run a one-shot blind exam on the locked holdout vault (session > sandbox_until)")
    rlv.add_argument("name", help="finalist experiment name to evaluate on the untouched vault")
    rlv.add_argument("--baseline", default=None, help="baseline experiment for vault comparison (default: sonnet_v6)")
    rlv.add_argument("--force", action="store_true", help="allow running before min_vault_passes settle")
    rsh = rsub.add_parser("shadow", help="run a 2-Stage Sonnet desk in live shadow mode on one pass")
    rsh.add_argument("session", help="session date YYYY-MM-DD")
    rsh.add_argument("slot", help="pass slot: night, morning, midday, late")
    rsh.add_argument("--name", default="shadow_v7_desk", help="replay experiment name (default: shadow_v7_desk)")
    rsh.add_argument("--variant", default="calibrated_flat", help="rubric variant (default: calibrated_flat)")
    rsh.add_argument("--stage2-model", default="claude-sonnet-5-5", help="Stage-2 PM model (default: claude-sonnet-5-5)")
    rsh.add_argument("--stage2-effort", default="high", help="Stage-2 PM effort (default: high)")
    rj = rsub.add_parser("jury", help="run the 3-ballot jury (meridian_v9 rubric, Sonnet 5.5 medium) in shadow mode on one pass")
    rj.add_argument("session", help="session date YYYY-MM-DD")
    rj.add_argument("slot", help="pass slot: night, morning, midday, late")
    rj.add_argument("--meridian", action="store_true", help="include point-in-time Meridian SEC financials, dilution & FRED credit regime")
    rj.add_argument("--json", action="store_true", help="print machine-readable JSON")

    # `fr audit` parses its own options (paper/audit.py): everything after the word is handed to it as it is.
    raw = list(sys.argv[1:] if argv is None else argv)
    at = 2 if raw[:1] == ["--profile"] else 1 if raw[:1] and raw[0].startswith("--profile=") else 0
    audit_args = raw[at + 1:] if raw[at:at + 1] == ["audit"] else None
    a = p.parse_args(raw[:at + 1] if audit_args is not None else argv)
    if a.profile:
        profiles.apply(a.profile)
    elif os.environ.get("FR_PROFILE"):
        profiles.apply(os.environ["FR_PROFILE"])
    if a.cmd == "bars":
        from .market import basket_library
        from .paper import book
        if profiles.is_smallcap():
            from . import smallcap
            base_syms = smallcap.screen_universe()
            extra = sorted({s for s in book.symbols_held() if s not in set(base_syms)}) if book.ROOT.exists() else []
        else:
            base_syms = bar_universe()
            watch = [m["symbol"] for b in basket_library()["baskets"] for m in b["members"]]
            extra = sorted({s for s in [*watch, *book.symbols_held()] if s not in set(base_syms)})
        if a.intraday:
            from .paper import learn
            print(json.dumps(bars.collect_intraday(learn.intraday_symbols(), a.intraday)))
            return
        if a.pending:
            if not extra:
                print(json.dumps({"symbols": 0, "failed": []}))
                return
            print(json.dumps(bars.collect(extra, "2y")))
            return
        symbols = [s.strip().upper() for s in a.symbols.split(",")] if a.symbols else base_syms + extra
        all_syms = symbols + ([] if a.symbols else list(bars.INDEXES))
        stats = bars.collect(all_syms, a.duration)
        print(json.dumps(stats))
        failed = stats.get("failed") or []
        bench = profiles.active().benchmark
        if not a.symbols and (bench in failed or "SPY" in failed or len(failed) > max(10, int(0.10 * len(all_syms)))):
            sys.exit(1)
    elif a.cmd == "brief":
        as_of = date.fromisoformat(a.as_of) if a.as_of else _today()
        brief = journal.build_brief(as_of)
        print(f"journal/briefs/{as_of}.json  pairs={len(brief['factor_pairs'])} bars_through={brief['bars_through']}")
    elif a.cmd == "x":
        from . import xfeed
        if a.job == "login":
            xfeed.login()
        elif a.job == "audit-login":
            xfeed.audit_login()
        elif a.job == "audit":
            r = xfeed.audit(limit=a.limit, per=a.per, pause=a.pause, days=a.days, handles=a.handles)
            print(json.dumps(r))
            sys.exit(0 if r["ok"] else 1)
        else:
            r = xfeed.pull(headless=False if a.show else None, hours=a.hours)
            print(json.dumps(r))
            sys.exit(0 if r["ok"] else 1)
    elif a.cmd == "watch":
        from . import watch
        if a.telegram_chats:
            print("\n".join(watch.telegram_chats()) or "no chats yet: send the bot a message in Telegram first")
        else:
            watch.test() if a.test else watch.run()
    elif a.cmd == "ops":
        from . import ops
        if a.action == "check":
            rep = ops.check(days=a.days, run_tests=a.tests)
            print(json.dumps(rep, indent=1) if a.json else ops.format_report(rep))
            sys.exit(0 if rep["ok"] else 1)
        elif a.action == "notify":
            if len(a.args) < 2:
                sys.exit("usage: fr ops notify <title> <message>")
            ok = ops.notify(a.args[0], " ".join(a.args[1:]))
            print("sent" if ok else "not sent")
        elif a.action == "rotate-logs":
            res = ops.rotate_logs(max_bytes=int(a.max_mb * 1024 * 1024), keep=a.keep)
            print(json.dumps(res, indent=1) if a.json else ops.format_rotation(res))
        else:
            res = ops.guard(base=a.base, allow_screen=a.allow_screen, max_lines=a.max_lines)
            print(json.dumps(res, indent=1) if a.json else ops.format_guard(res))
            sys.exit(0 if res["ok"] else 1)
    elif a.cmd == "org":
        from . import org
        sys.exit(org.main(a.org_args))
    elif a.cmd == "trading-day":
        if a.tomorrow:
            sys.exit(0 if journal.is_trading_day(_today() + timedelta(days=1)) else 1)
        sys.exit(0 if _trading_day(a.full, a.half, a.closing) else 1)
    elif a.cmd == "serve":
        from . import serve
        serve.run(a.port)
    elif a.cmd == "pass":
        from . import passes
        out = passes.run(a.name, a.shadow)
        print(f"pass {a.name}{' (shadow)' if a.shadow else ''}: {'recorded ' + out['recorded'] if out.get('recorded') else 'NOTHING RECORDED'}"
              f"{'; ' + out['error'] if out.get('error') else ''} in {out.get('minutes', 0)} min, {out.get('agents') or 0} agents, {len(out.get('refused') or [])} refused")
        for r in out.get("refused") or []:
            print(f"  refused {r}")
        print(out.get("message") or "")
        sys.exit(0 if out["ok"] else 1)
    elif a.cmd == "quotes":
        from . import quotes
        print(quotes.text(quotes.fetch(a.names)))
    elif a.cmd == "baskets":
        from . import basket_check
        basket_check.main(a.json)
    elif a.cmd == "smallmid":
        from . import smallmid
        doc, change = smallmid.build()
        print(f"{change['names']} names from a pool of {change['pool']}; {len(change['added'])} added, {len(change['left'])} left")
        if change["added"]:
            print("added: " + " ".join(change["added"]))
        for s, why in sorted(change["left"].items()):
            print(f"left: {s} ({why})")
        if a.write:
            print(smallmid.write(doc))
            if change["added"]:   # the screen needs their history tonight; the daily pull would only come tomorrow
                print(json.dumps(bars.collect(change["added"], "5y")))
            # Market values come from the same listing and are refreshed about as often (caps.py). The names just
            # added are named here: the universe this process loaded doesn't have them yet.
            from . import caps
            try:
                cap_doc, cap_change = caps.build(want=sorted({*caps.names(), *doc["stocks"]}))
                print(caps.write(cap_doc))
                print(json.dumps(cap_change))
            except ValueError as e:
                print(f"market values not refreshed: {e}; run `fr caps`")
        else:
            print("nothing written; --write writes the file")
    elif a.cmd == "smallcap":
        from . import smallcap
        doc, change = smallcap.build()
        print(
            f"{change['names']} small-cap names ({change['biotech']} biotech, {change['names'] - change['biotech']} non-biotech) "
            f"from a pool of {change['pool']}; {len(change['added'])} added, {len(change['left'])} left"
        )
        if change["added"]:
            sample = " ".join(change["added"][:40])
            more = f" (+{len(change['added']) - 40} more)" if len(change["added"]) > 40 else ""
            print(f"added: {sample}{more}")
        for s, why in sorted(change["left"].items())[:40]:
            print(f"left: {s} ({why})")
        if len(change["left"]) > 40:
            print(f"  ... and {len(change['left']) - 40} more left")
        if a.write:
            from . import storage
            print(smallcap.write(doc))
            missing_bars = [s for s in doc["stocks"] if storage.stamp(bars.bars_path(s)) is None]
            to_pull = sorted({*change["added"], *missing_bars})
            if to_pull:
                print(f"pulling 5y daily bars for {len(to_pull)} symbols without local history...")
                print(json.dumps(bars.collect(to_pull, "5y")))
        else:
            print("nothing written; --write writes smallcap_stocks.json and backfills 5y bars")
    elif a.cmd == "caps":
        from . import caps
        if a.past:
            doc, change = caps.build_past()
            print(caps.write_past(doc))
            return print(json.dumps(change))
        try:
            doc, change = caps.build(use_meridian=a.meridian)
        except ValueError as e:
            sys.exit(f"fr caps refused: {e}")
        print(caps.write(doc))
        print(json.dumps(change))
    elif a.cmd == "screen":
        from . import screen
        try:
            path, payload = screen.write_live(a.live) if a.live else screen.write()
        except (ValueError, RuntimeError) as e:
            sys.exit(f"fr screen refused: {e}")
        print(path)
        print(screen.summary(payload))
        if a.live:
            from .paper import features, packets
            try:
                pk = packets.build(a.live, payload)
                print(f"packets: {pk['index']} ({pk['count']} candidate SEC packets + MARKET.md)")
            except Exception as e:  # noqa: BLE001 - packets must never break a live screen
                logging.warning("packet_build_failed slot=%s error=%r", a.live, e)
            try:
                ft = features.extract_pass_features(payload["session"], a.live)
                print(f"features: {ft['path']} ({ft['intraday_covered']}/{ft['candidates']} 5m intraday, {ft['daily_covered']} daily)")
            except Exception as e:  # noqa: BLE001 - features must never break a live screen
                logging.warning("feature_extract_failed slot=%s error=%r", a.live, e)
    elif a.cmd == "edgar":
        from . import edgar
        try:
            if a.edgar_cmd == "read":
                print(edgar.read_url(a.url, max_chars=a.max_chars))
            elif a.edgar_cmd == "backfill":
                sd = date.fromisoformat(a.start)
                ed = date.fromisoformat(a.end) if a.end else _today()
                def _on_chunk(c0, c1, n_ev, n_f4):
                    print(f"  {c0}..{c1}: +{n_ev} events ({n_f4} Form 4 XMLs fetched)", flush=True)
                res = edgar.backfill(
                    sd, ed, chunk_days=a.chunk_days, include_form4=not a.no_form4,
                    max_form4_per_chunk=a.max_form4, out_path=a.out, on_chunk=_on_chunk,
                )
                print(f"\nEDGAR backfill saved to {res['path']}: {res['count']:,} events across {res['chunks']} chunks "
                      f"({res['form4_xml_fetched']} Form 4 XMLs fetched, truncated={len(res['truncated'])})")
            elif a.edgar_cmd == "study":
                res = edgar.study(a.file)
                print(json.dumps(res, indent=1) if a.json else edgar.format_study_md(res))
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            sys.exit(f"fr edgar refused: {e}")
    elif a.cmd == "lake":
        from . import meridian, quant_lab
        try:
            if a.lake_cmd == "status":
                print(json.dumps(meridian.status(), indent=2))
            elif a.lake_cmd == "sync":
                res = meridian.sync()
                out = {"hot": res}
                if a.backtest:
                    out["backtest"] = meridian.sync_backtest(start_date=a.start)
                print(json.dumps(out, indent=2))
            elif a.lake_cmd == "inspect":
                sym = a.symbol.strip().upper()
                as_of = a.as_of or _today().isoformat()
                doc = {
                    "symbol": sym,
                    "as_of": as_of,
                    "corporate_actions": meridian.corporate_actions([sym], as_of, forward_days=0).get(sym),
                    "fundamentals": meridian.fundamental_card(sym, as_of),
                    "dilution_distress": meridian.dilution_distress(sym, as_of),
                    "sleeve2": meridian.sleeve2_signals(sym, as_of),
                    "positioning": meridian.positioning(sym, as_of),
                    "opra_iv_shadow": meridian.opra_iv(sym, as_of),
                    "credit_regime": meridian.credit_regime(as_of),
                }
                if a.json:
                    print(json.dumps(doc, indent=2))
                else:
                    print(meridian.format_primary_packet_section(sym, as_of) or f"{sym}: no primary Meridian data")
                    if line := meridian.format_primary_card_line(sym, as_of):
                        print(f"\nCard: {line}")
                    if pos := doc["positioning"]:
                        print(f"Positioning (shadow): {json.dumps(pos)}")
            elif a.lake_cmd == "study":
                rep = quant_lab.run_study(start_date=a.start, oos_split=a.oos_split)
                print(json.dumps(rep, indent=2) if a.json else quant_lab.format_report(rep))
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            sys.exit(f"fr lake refused: {e}")
    elif a.cmd == "features":
        from .paper import features
        out_dir = (journal.JOURNAL / "features") if a.journal else None
        try:
            if a.feat_cmd == "build":
                res = features.build_all_passes(out_dir=out_dir)
                print(f"features built for {res['passes']} passes in {res['dir']}: "
                      f"{res['total_candidates']} candidates ({res['total_intraday_covered']} intraday 5m, {res['total_daily_covered']} daily)")
            elif a.feat_cmd == "study":
                res = features.study_features(out_dir=out_dir)
                print(json.dumps(res, indent=1) if a.json else features.format_study_md(res))
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            sys.exit(f"fr features refused: {e}")
    elif a.cmd == "earnings":
        from . import earnings
        print(json.dumps(earnings.pull()))
    elif a.cmd == "market":
        from . import market
        as_of = date.fromisoformat(a.as_of) if a.as_of else _today()
        rows = market.build(as_of)
        a.out.write_text(json.dumps(rows, separators=(",", ":"), default=journal._json_default) + "\n")
        counts = {}
        for r in rows:
            counts[r["section"]] = counts.get(r["section"], 0) + 1
        print(f"{a.out}  " + " ".join(f"{k}={v}" for k, v in counts.items()))
    elif a.cmd == "dashboard":
        import webbrowser

        from . import localdash
        out = a.out or localdash.DEFAULT_OUT
        info = localdash.build(out, date.fromisoformat(a.as_of) if a.as_of else None)
        print(f"{info['out']}  market_rows={info['market_rows']} ({info['market']})")
        if not a.no_open:
            webbrowser.open(out.resolve().as_uri())
    elif a.cmd == "publish":
        from . import publish
        info = publish.run(pull=a.pull, force=a.force)
        what = "published" if info["pushed"] else "nothing changed, not pushed"
        extra = "".join(f"; {k}: {info[k]}" for k in ("paper", "failed") if info.get(k))
        print(f"{what} at {info['at']} ({info['market']}): {info['url']}{extra}")
    elif a.cmd == "audit":
        from .paper import audit
        audit.main(audit_args)
    elif a.cmd == "replay":
        _replay(a)
    elif a.cmd == "paper":
        _paper(a)


def _replay(a) -> None:
    from .paper import replay

    try:
        if a.replay_cmd == "list":
            ps = replay.list_passes()
            exps = replay.list_experiments()
            print(f"Replayable frozen passes ({len(ps)} total, {sum(p['settled_frac'] >= 0.8 and p['has_marks'] for p in ps)} settled >=80%):")
            for p in ps:
                print(f"  {p['key']:<20} {p['version']:<6} cands={p['candidates']:>2} covered={p['covered']:>2} "
                      f"settled={p['settled']:>2} ({p['settled_frac']*100:>3.0f}%) live_takes={p['live_takes']:>2} marks={'yes' if p['has_marks'] else 'NO'}")
            print(f"\nBuilt-in variants: {', '.join(replay.VARIANTS)}")
            for k, v in replay.VARIANTS.items():
                print(f"  {k:<12} {v['description']}")
            print(f"\nSaved replay experiments ({len(exps)}):")
            for e in exps:
                print(f"  {e['name']:<24} {str(e['variant']):<14} {str(e['model']):<18} {e['passes_ok']}/{e['passes_total']} ok  "
                      f"side={e['include_side']} shuffle={e['shuffle']}")
        elif a.replay_cmd == "dossier":
            text, meta = replay.build_dossier(
                a.session, a.slot,
                include_side=a.side, include_micro=a.micro, include_regime=a.regime,
                include_market=a.market, include_market_tape=a.market_tape,
                include_peer=a.peer, include_edgar=a.edgar, include_options=a.options,
                include_meridian=a.meridian, shuffle=a.shuffle,
            )
            print(json.dumps(meta, indent=1) if a.meta_only else text)
        elif a.replay_cmd == "run":
            def _progress(r: dict) -> None:
                status = f"OK ({len(r['proposals'])} verdicts, {sum(p['decision']=='take' for p in r['proposals'])} takes)" if r["ok"] else f"FAIL ({r.get('error')})"
                cost = f" ${r['cost_usd']:.2f}" if r.get("cost_usd") else ""
                cache_tag = f" [cache:{r['cache_read_tokens']//1000}k]" if r.get("cache_read_tokens") else ""
                sec = r.get("seconds")
                dur = f"{sec:.0f}s" if sec is not None else f"{r['minutes']:.2f}m"
                print(f"  {r['session']}-{r['pass']:<7} {status} in {dur}{cost}{cache_tag}", flush=True)

            out = replay.run_experiment(
                a.name,
                variant=a.variant,
                prompt_file=a.prompt_file,
                model=a.model or replay.DEFAULT_MODEL,
                effort=a.effort,
                stage2_model=a.stage2_model,
                stage2_effort=a.stage2_effort,
                passes_spec=a.passes_spec,
                workers=a.workers,
                include_side=a.side,
                include_micro=a.micro,
                include_regime=a.regime,
                include_market=a.market,
                include_market_tape=a.market_tape,
                include_peer=a.peer,
                include_edgar=a.edgar,
                include_options=a.options,
                include_meridian=a.meridian,
                shuffle=a.shuffle,
                chunk_size=a.chunk_size,
                fast=a.fast,
                compact=a.compact,
                single_report=a.single_report,
                max_report_chars=a.max_report_chars,
                hypothesis=a.hypothesis,
                since=a.since,
                limit=a.limit,
                force=a.force,
                on_done=_progress,
            )
            print(f"\nreplay {out['name']}: {out['ok']}/{out['total']} ok ({out['cached']} cached) in {out['wall_seconds']:.1f}s wall, cost=${out['cost_usd']:.2f}, saved in {out['dir']}")
            for f in out["failed"]:
                print(f"  ! {f}")
            sys.exit(0 if out["ok"] == out["total"] else 1)
        elif a.replay_cmd == "sweep":
            specs = []
            for raw in a.arms:
                if ":" not in raw:
                    raise ValueError(f"sweep arm must be <name>:<variant_or_path>, got {raw!r}")
                nm, tgt = raw.split(":", 1)
                specs.append((nm, tgt))

            def _sprog(arm_name: str, r: dict) -> None:
                status = f"OK ({sum(p['decision']=='take' for p in r['proposals'])}t/{len(r['proposals'])})" if r["ok"] else f"FAIL ({r.get('error')})"
                cost = f" ${r['cost_usd']:.2f}" if r.get("cost_usd") else ""
                cache_tag = f" [cache:{r['cache_read_tokens']//1000}k]" if r.get("cache_read_tokens") else ""
                sec = r.get("seconds")
                dur = f"{sec:.0f}s" if sec is not None else f"{r['minutes']:.2f}m"
                print(f"  [{arm_name:<12}] {r['session']}-{r['pass']:<7} {status} in {dur}{cost}{cache_tag}", flush=True)

            use_fast = not a.full
            outs = replay.run_sweep(
                specs,
                model=a.model or replay.DEFAULT_MODEL,
                effort=a.effort,
                passes_spec=a.passes_spec,
                workers=a.workers,
                include_side=a.side,
                include_micro=a.micro,
                include_regime=a.regime,
                include_market=a.market,
                include_market_tape=a.market_tape,
                include_peer=a.peer,
                include_edgar=a.edgar,
                include_meridian=a.meridian,
                shuffle=a.shuffle,
                fast=use_fast,
                compact=use_fast,
                single_report=use_fast,
                since=a.since,
                limit=a.limit,
                force=a.force,
                on_done=_sprog,
            )
            print()
            all_ok = True
            for out in outs:
                print(f"sweep {out['name']}: {out['ok']}/{out['total']} ok ({out['cached']} cached) in {out['wall_seconds']:.1f}s wall, cost=${out['cost_usd']:.2f}")
                if out["ok"] != out["total"]:
                    all_ok = False
                    for f in out["failed"]:
                        print(f"  ! {f}")
            sys.exit(0 if all_ok else 1)
        elif a.replay_cmd == "score":
            cmp_to = None if (a.compare or "").lower() == "none" else a.compare
            res = replay.score_experiment(a.name, compare=cmp_to, split=a.split, all_so_far=a.all_so_far)
            print(json.dumps(res, indent=1, default=journal._json_default) if a.json else replay.format_report(res))
        elif a.replay_cmd == "board":
            reg = replay.build_registry(baseline=a.baseline, split=a.split, min_passes=a.min_passes)
            print(json.dumps(reg, indent=1, default=journal._json_default) if a.json else replay.format_leaderboard_md(reg))
        elif a.replay_cmd == "lab":
            from .paper import lab
            if a.lab_cmd == "status":
                cfg = lab.load_config()
                vs = lab.vault_status()
                champ = lab.current_champion()
                q = lab.load_queue()
                pend = [it for it in q if it.get("status") == "pending"]
                print(f"Lab model:       {cfg['model']} (hard guardrail; default budget ${cfg['default_budget_usd']:.0f})")
                print(f"Sandbox cutoff:  <= {vs['sandbox_until']} ({vs['sandbox_settled']} settled passes)")
                if champ:
                    print(f"Sandbox #1:      {champ['name']} (gap {champ['def_gap_bp']:+.1f}bp, {champ['mean_r']:+.2f}R, IC {champ['rank_ic']:+.3f})")
                else:
                    print("Sandbox #1:      none yet")
                v_note = "READY" if vs["ready"] else f"need {vs['min_vault_passes']}"
                print(f"Locked Vault:    > {vs['sandbox_until']} — {vs['vault_settled']} settled / {vs['vault_pending']} pending ({v_note})")
                print(f"Queue:           {len(pend)} pending / {len(q)} total")
            elif a.lab_cmd == "add":
                it = lab.enqueue(
                    a.name, variant=a.variant, prompt_file=a.prompt_file,
                    micro=a.micro, regime=a.regime, side=a.side,
                    market=a.market, market_tape=a.market_tape, peer=a.peer, edgar=a.edgar, options=a.options,
                    meridian=a.meridian, chunk_size=a.chunk_size, stage2_model=a.stage2_model, stage2_effort=a.stage2_effort,
                    effort=a.effort, hypothesis=a.hypothesis,
                )
                ck = f", chunk_size={it['chunk_size']}" if it.get("chunk_size") else ""
                s2 = f", stage2={it['stage2_model']}" if it.get("stage2_model") else ""
                print(f"queued {it['name']} ({it['variant']}, micro={it['micro']}, regime={it['regime']}, side={it['side']}{ck}{s2})")
            elif a.lab_cmd == "cycle":
                res = lab.run_cycle(budget_usd=a.budget, max_items=a.max_items, on_status=lambda m: print(m, flush=True))
                print("\n" + res["digest"].strip())
            elif a.lab_cmd == "errors":
                pm = lab.error_postmortem(a.name, top_k=a.top)
                print(f"=== {a.name} — Worst Losing Takes ===")
                for r in pm["worst_takes"]:
                    print(f"  {r['pass']} {r['candidate']:<18} {r['setup']:<20} c{r['conviction']} {r['ret_bp']:+6.0f}bp ({r['r_mult']:+.2f}R) | {r['reason']}")
                print(f"\n=== {a.name} — Biggest Missed Winners ===")
                for r in pm["biggest_missed_winners"]:
                    print(f"  {r['pass']} {r['candidate']:<18} {r['setup']:<20} c{r['conviction']} {r['ret_bp']:+6.0f}bp | {r['reason']}")
            elif a.lab_cmd == "vault":
                res = lab.run_vault_exam(a.name, baseline=a.baseline, force=a.force)
                ov, bo = res["challenger_overall"], res["baseline_overall"]
                print(f"VAULT EXAM ({res['vault_passes']} untouched passes): {res['challenger']} vs {res['baseline']}")
                print(f"  Challenger: {ov.get('takes')} takes | gap {ov.get('default_gap_bp')}bp | {ov.get('take_mean_r')}R | IC {ov.get('rank_ic')}")
                print(f"  Baseline:   {bo.get('takes')} takes | gap {bo.get('default_gap_bp')}bp | {bo.get('take_mean_r')}R | IC {bo.get('rank_ic')}")
                print(f"  Verdict:    {'PASS — Ready for live promotion' if res['promoted'] else 'FAIL — Keep exploring'}")
        elif a.replay_cmd == "shadow":
            out = replay.run_shadow(
                a.session, a.slot,
                name=a.name, variant=a.variant,
                stage2_model=a.stage2_model, stage2_effort=a.stage2_effort,
            )
            print(f"shadow {out['name']} ({a.session}-{a.slot}): {out['ok']}/{out['total']} ok in {out['wall_seconds']:.1f}s, cost=${out['cost_usd']:.2f} -> {out['dir']}")
            for f in out["failed"]:
                print(f"  ! {f}")
            sys.exit(0 if out["ok"] == out["total"] else 1)
        elif a.replay_cmd == "jury":
            from .paper import jury
            out = jury.run_shadow_jury(a.session, a.slot, include_meridian=a.meridian)
            if a.json:
                print(json.dumps(out, indent=2))
            else:
                print(f"jury shadow ({a.session}-{a.slot}): {len(out['jury_takes'])} raw takes, {len(out['full_takes'])} full takes "
                      f"in {out['seconds']:.1f}s, cost=${out['cost_usd']:.2f}")
                print(f"  raw  -> {out['jury_path']}")
                for t in out["jury_takes"]:
                    print(f"    TAKE {t['name']:<10} {t['direction']:<5} hedge={str(t['hedge']):<5} p={t['p_win']}% | {t['reason'][:100]}")
                print(f"  full -> {out['full_path']}")
                for t in out["full_takes"]:
                    print(f"    TAKE {t['name']:<10} {t['direction']:<5} hedge={str(t['hedge']):<5} p={t['p_win']}% | {t['reason'][:100]}")
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        sys.exit(f"fr replay {a.replay_cmd} refused: {e}")


def _looking(a) -> bool:
    """True when this run only looks. A tick started by deploy/run.sh is a scheduled one and counts; a tick run
    by hand writes nothing and sends nothing unless --execute says so."""
    return not (os.environ.get("FR_SCHEDULED") == "1" or getattr(a, "execute", False))


def _dry_tag(dry: bool, looking: bool) -> str:
    if looking:
        return " (a look: nothing sent; add --execute to trade)"
    return " (dry run: set FR_PAPER_SEND=1 to send)" if dry else ""


def _notify(job: str, warnings: list[str]) -> None:
    """Print a job's warnings and, on a Mac, raise a notification, so a failure isn't found days later in a
    log. Best effort: a notification that can't be shown changes nothing."""
    for w in warnings:
        print(f"  ! {w}")
    if not warnings:
        return
    from . import watch

    text = warnings[0] if len(warnings) == 1 else f"{len(warnings)} warnings. First: {warnings[0]}"
    watch.mac_notify(f"Paper {job}", text)


def _keep_depth(session: str) -> None:
    """The pass's research depth, kept beside the verdicts (paper/depth.py); it never stops a pass recording."""
    try:
        from .paper import depth
        m = depth.measure()
        if m["measured"] and depth.keep(date.fromisoformat(session), m):
            for f in m["flags"]:
                print(f"  note: {f}")
            if m["thin"]:
                print(f"  note: research was thin for {', '.join(sorted(m['thin']))} (uv run fr paper depth)")
    except Exception as e:  # noqa: BLE001
        print(f"  note: research depth not kept ({type(e).__name__}: {e})")


def _keep_reports(session: str, kind: str) -> None:
    """Every research agent's report, kept for the record (paper/depth.py); it never stops a pass recording."""
    try:
        from .paper import depth
        if path := depth.keep_reports(date.fromisoformat(session), kind):
            print(f"  research reports kept in {path}")
    except Exception as e:  # noqa: BLE001
        print(f"  note: research reports not kept ({type(e).__name__}: {e})")


def _research(a) -> None:
    """The research pass's commands. They only read and write the journal; none of them reaches the gateway."""
    from .paper import learn, proposals

    def draft() -> dict:
        if len(a.args) != 1:
            sys.exit(f"usage: fr paper {a.job} <draft.json>")
        return json.loads(Path(a.args[0]).read_text())

    try:
        if a.job == "propose":
            d = draft()
            if d.get("pass") in proposals.NEW_PASSES:   # one of the three daily passes (paper/daily.py)
                from .paper import daily
                path, doc, notes = daily.record(d)
                mine = [p for p in doc["proposals"] if p.get("pass") == d["pass"]]
                takes = [p for p in mine if p["decision"] == "take"]
                tail = ("The order job trades them within about a minute."
                        if profiles.active().live_orders
                        else "Shadow-scored profile: no broker orders are routed (marks and IBKR spreads are archived after the pass).")
                print(f"{path}: the {d['pass']} pass for {doc['session']} is recorded: {len(mine)} verdicts, {len(takes)} takes, "
                      f"{doc['passes'][-1]['reviews']} trades reviewed. {tail}")
                for p in takes:
                    legs = " / ".join(filter(None, [p["long"] and "long " + ", ".join(p["long"]), p["short"] and "short " + ", ".join(p["short"])]))
                    print(f"  {p['id']}  {p['name'][:24]:<24} conviction {p['conviction']}  {p['plan']['horizon_days']}d, stop {abs(p['plan']['stop']['spread_pct']):g}%  {legs}")
                for n in notes:
                    print(f"  note: {n}")
                _keep_depth(doc["session"])
                _keep_reports(doc["session"], d["pass"])
                return
            sys.exit(f'fr paper propose refused: the draft needs "pass": one of {", ".join(proposals.NEW_PASSES)}')
        elif a.job == "postmortem":
            print(learn.record_postmortems(draft()))
        elif a.job == "desk":
            print(learn.desk())
        elif a.job == "learn":
            print(learn.brief())
        elif a.job == "hedges":
            if not a.args:
                sys.exit("usage: fr paper hedges SYMBOL [SYMBOL ...]  (several symbols are one equal-weight side)")
            print(f"{', '.join(a.args)} against each ETF, daily returns over 60 sessions:")
            for r in learn.hedges(a.args):
                print(f"  {r['hedge']:<6} correlation {r['corr_60d']:+.2f}  beta {r['beta_60d']:.2f}")
    except (ValueError, FileNotFoundError, FileExistsError, KeyError) as e:
        sys.exit(f"fr paper {a.job} refused: {e}")


def _paper(a) -> None:
    from .paper import book
    from .paper.broker import IBPaper, PaperSettings

    if a.job in ("propose", "postmortem", "desk", "learn", "hedges"):
        return _research(a)
    if a.job == "depth":
        # How much research each candidate got, from this session's transcripts (paper/depth.py). `args`: a session id.
        from .paper import depth
        return print(depth.report(depth.measure(a.args[0] if a.args else None)))
    if a.job == "packet":
        # Build pre-fetched primary-source packets (EDGAR Exhibit 99.1 + MARKET.md) for a live screen slot.
        from .paper import packets
        slot = a.args[0] if a.args else "night"
        pk = packets.build(slot)
        return print(f"packets: {pk['index']} ({pk['count']} candidate SEC packets + MARKET.md)")
    if a.job == "dataset":
        # The verdict table, one row per verdict with its outcome so far (paper/dataset.py). Journal and bars only.
        from .paper import dataset
        r = dataset.build()
        return print(f"paper dataset: {r['verdicts']} verdicts ({r['takes']} takes, {r['settled']} settled, {r['closed']} closed trades) "
                     f"in {r['path']}; by version: " + ", ".join(f"{k} {v}" for k, v in r["versions"].items()))
    if a.job == "holds":
        # Every idea scored at every hold from 1 to 10 sessions (paper/holds.py). Journal and bars only.
        from .paper import holds
        return print(holds.report())
    if a.job == "side":
        # Facts recorded beside the verdicts and kept from the research passes (paper/side.py). No gateway.
        from .paper import side
        if a.args == ["report"]:
            return print(side.report())
        r = side.record(dry=_looking(a))
        print(f"paper side {r['session']}: " + (r.get("note") or f"{len(r['pulled'])} names pulled, {len(r['failed'])} failed, {r['have']} already had"))
        if r["failed"]:
            print("  ! nothing from Yahoo for " + ", ".join(r["failed"]) + "; the next run tries again")
        return
    if a.job == "options":
        from .paper import options
        slot = None
        rest = list(a.args or [])
        if rest and rest[0] in ("night", "late", "late2", "late3", "late4", "morning", "midday"):
            slot = rest.pop(0)
        sess = date.fromisoformat(rest.pop(0)) if rest and re.match(r"^\d{4}-\d{2}-\d{2}$", rest[0]) else _today()
        syms = [s.strip().upper() for s in rest[0].split(",") if s.strip()] if rest else None
        r = options.record(sess, slot=slot, symbols=syms)
        tag = f"{r['session']}-{slot}" if slot else r["session"]
        print(f"paper options {tag}: pulled {r['pulled']}/{r['requested']} ({r['failed']} failed), total archived {r['total_archived']} -> {r['path']}")
        return
    if a.job == "judge":
        from .paper import replay
        if not a.args:
            sys.exit("usage: fr paper judge <slot> [YYYY-MM-DD]")
        slot = a.args[0]
        sess = date.fromisoformat(a.args[1]) if len(a.args) > 1 else None
        try:
            res = replay.judge_live_pass(slot, session=sess)
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            sys.exit(f"fr paper judge refused: {e}")
        from .paper import jury
        cost_s = f" ${res['cost_usd']:.2f}" if res.get("cost_usd") else ""
        sec_s = f" in {res['seconds']:.0f}s" if res.get("seconds") is not None else ""
        print(f"v9 jury judge [{jury.JURY_VARIANT}] ({res['session']}-{res['pass']}): {res['verdicts']} verdicts, "
              f"{len(res['takes'])} takes{sec_s}{cost_s} -> {res['path']}")
        print(f"  summary: {res['summary']}")
        for t in res["takes"]:
            pl = t.get("plan") or {}
            st = (pl.get("stop") or {}).get("spread_pct")
            hdg = t.get("hedge") if "hedge" in t else "default"
            print(f"  #{t['rank']:<2} TAKE {t['candidate']:<14} c{t['conviction']} p_win={t['p_win']}% "
                  f"hedge={hdg} {pl.get('horizon_days')}d stop={st}% | {t['reason']}")
        return
    if a.job == "preflight":
        # Deterministic gateway check before a pass or close job: auto-restarts a hung gateway silently, pings Telegram
        # only if a phone/TWS live session (10197) is blocking quotes or if restarting didn't recover it.
        from .paper import gateway
        label = " ".join(a.args).strip() or "Scheduled pass"
        res = gateway.preflight(label, check_quotes=not a.no_quotes)
        print(f"paper preflight ({label}): {res['status']}" + (f" ({res.get('detail') or res.get('note')})" if res.get("detail") or res.get("note") else ""))
        sys.exit(0 if res["ok"] else 1)
    today = _today()
    if a.job in ("close", "sync") and not journal.is_trading_day(today):
        logging.info("market_closed date=%s", today)
        return
    looking = _looking(a) if a.job in ("enter", "close") else False
    # A close job that starts late (the Mac woke from sleep, say) must not send after the auction cutoff:
    # market-on-close by 10 minutes before the session close (3:50 PM ET full day, 12:50 PM ET half day).
    # Missed exits go out the next session, since a trade past its time limit exits at the next check.
    # Dry runs ("a look") are still allowed at any time of day so the operator can inspect pending exits.
    now_dt = datetime.now(NY)
    close_dt = datetime.combine(today, journal.close_time(today), NY)
    late_limit = False
    if a.job == "close" and not looking:
        # Idempotent for the scheduled backup trigger (15:46 / 12:46 ET): if today's exits file already exists,
        # exit 0 cleanly instead of crashing with FileExistsError (any rejected/unexited shares are swept by paper-enter).
        if not a.flatten and (book.ROOT / "exits" / f"{today}.json").exists():
            ok, why = book.close_complete(today)
            if ok:
                print(f"paper close {today}: already completed")
            else:
                print(f"paper close {today}: exits file already exists ({why}); remaining unexited shares are handled by paper-enter")
            return
        if PaperSettings().send:
            moc_end = close_dt - timedelta(minutes=10, seconds=1)
            late_end = close_dt - timedelta(minutes=1)
            if close_dt - timedelta(minutes=30) <= now_dt <= moc_end:
                late_limit = False
            elif moc_end < now_dt <= late_end:
                late_limit = True
            else:
                from .config import CT
                lo, hi = (close_dt - timedelta(minutes=30)).astimezone(CT), late_end.astimezone(CT)
                print(f"paper close: {now_dt.astimezone(CT):%-I:%M %p} CT is outside {lo:%-I:%M %p}-{hi:%-I:%M %p} CT, so nothing was sent")
                sys.exit(1)
    if a.job == "enter":
        # The three-pass book's order job (paper/entries.py): trades a pass's takes and exits once it has recorded.
        from .paper import entries
        try:
            r = asyncio.run(entries.run(dry=looking))
        except (TimeoutError, ConnectionError, OSError) as e:
            if not looking and (healed := entries.heal_gateway({"_broker": f"the gateway couldn't be asked for quotes ({type(e).__name__})"})):
                entries.retry_soon()
                print(f"paper enter: {type(e).__name__}: {e}; {healed}")
                return
            raise
        if not looking and (healed := entries.heal_gateway(r.get("no_quote") or {})):   # after the run: its connection is closed
            note = healed + "; the next try is in a minute or two."
            r["warnings"].append(note)
            entries.retry_soon(note=note)
        elif not r["dry_run"]:
            # After the orders, never before them: each verdict's bid and ask, takes and passes alike, so the record
            # can say whether it was tradeable (paper/spreads.py). It only reads quotes and never fails the run.
            from .paper import spreads
            try:
                if took := asyncio.run(spreads.keep()):
                    print("paper enter: spreads recorded for " + ", ".join(f"{k} ({m.replace('_', ' ')})" for k, m in took))
            except Exception as e:  # noqa: BLE001
                print(f"paper enter: spreads not recorded ({type(e).__name__}: {e}); the next run tries again")
        if r.get("note") and not any(r[k] for k in ("passes", "orders", "warnings")):
            # launchd runs this every minute; a run with nothing to do stays out of the log
            return None if os.environ.get("FR_SCHEDULED") == "1" else print(f"paper enter: {r['note']}")
        tag = _dry_tag(r["dry_run"], looking)
        print(f"paper enter {r['at']}{tag}: {r['venue'] or 'no'} session, passes {', '.join(r['passes']) or 'none new'}, "
              f"{len(r['new'])} new trades, {len(r['exits'])} exits, {len(r['orders'])} orders" + (f"; {r['note']}" if r.get("note") else ""))
        for o in r["orders"]:
            print(f"  {o['trade_id']:<16} {o['action']:<4} {o['shares']:>6} {o['symbol']:<6} limit {o['limit']:.2f}  {o.get('status', '')}")
        for k in r["skipped"]:
            print(f"  skipped {k['name']}: {k['reason']}")
        _notify("enter", r["warnings"])
    elif a.job == "close":
        from . import watch
        try:
            out = asyncio.run(book.close_session(today, flatten=a.flatten, dry=looking, late_limit=late_limit))
        except Exception as e:
            if not looking:
                watch.send("Paper close FAILED", f"paper-close failed on {today}: {type(e).__name__}: {str(e)[:180]}. Check paper-close.log.")
            raise
        tag = _dry_tag(out["dry_run"], looking)
        mode = " (late crossing limit)" if late_limit else ""
        print(f"paper close {today}{mode}{tag}: {len(out['exits'])} exits, {len(out['orders'])} orders")
        for e in [*out["exits"], *out["retried"]]:
            print(f"  {e['trade_id']}: {e['reason']}")
        _notify("close", out["warnings"])
        if not looking:
            dead = [o for o in out.get("orders", []) if o.get("status") in book.DEAD]
            if dead:
                watch.send("Paper close order rejected", f"{len(dead)} close order(s) were not accepted on {today}; check paper-close.log.")
            elif late_limit and out.get("orders"):
                watch.send("Paper close ran late (limit fallback)", f"MOC cutoff passed on {today}; sent {len(out['orders'])} crossing limit exit orders before the bell.")
    elif a.job == "sync":
        out = asyncio.run(book.sync(today))
        print(f"paper sync {today}: {len(out['fills'])} fills, {len(out['positions'])} positions, net liquidation {out['net_liquidation']}")
        for m in out["mismatches"]:
            print(f"  ! {m}")
    elif a.job == "status":
        async def status():
            async with IBPaper(readonly=True) as b:
                return b.s.account, await b.net_liquidation(), await b.positions()
        account, nav, positions = asyncio.run(status())
        print(f"paper account {account} on port {PaperSettings().port}: net liquidation {nav}, {len(positions)} positions")
        print(f"orders {'ON (FR_PAPER_SEND=1)' if PaperSettings().send else 'off: dry runs only'}; "
              f"{'HALTED: ' + book.HALT.read_text().strip() if book.HALT.exists() else 'not halted'}")
        from . import portfolio
        for name in portfolio.running():
            d = drawdown.status(name)
            print(f"  {name} book ${d['value']:,.0f}, high ${d['peak']:,.0f}, pauses at ${d['pause_at']:,.0f}"
                  + (f"; PAUSED: {d['paused']}" if d["paused"] else ""))
        for m in book.reconcile(positions):
            print(f"  ! {m}")
    elif a.job == "report":
        print(book.summary_text())
        for w in book.alerts():
            print(f"  ! {w}")
        for r in book.rows():
            print(f"  {r['id']:<28} {r['state']:<8} {r['name'][:30]:<30} {r['bps'] if r['bps'] is not None else '-':>8} bp  {r['reason'] or ''}")
    elif a.job == "halt":
        book.HALT.parent.mkdir(parents=True, exist_ok=True)
        book.HALT.write_text((a.reason or "halted by hand") + "\n")
        print(f"{book.HALT} written: no new paper trades until fr paper resume")
    elif a.job == "resume" and a.book:
        d = drawdown.resume(a.book)
        print(f"{a.book} book resumed at ${d['value']:,.0f}; it pauses again at ${d['value'] - d['limit']:,.0f}")
    elif a.job == "resume":
        book.HALT.unlink(missing_ok=True)
        print("paper trading resumed")
