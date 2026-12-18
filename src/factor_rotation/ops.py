"""Operations health check, pre-PR guardrails, log rotation, and ops notifications (`fr ops`).

Built so an autonomous ops/hygiene agent (or the owner) can check the system in one deterministic, offline command
before deciding whether anything needs fixing, and verify that any proposed ops PR stays outside the trading
experiment's protected boundaries (versions.py SYSTEM files, paper/broker.py, PROJECT.md, journal/).

`check` and `guard` are strictly read-only and offline; `rotate-logs` only rotates oversized launchd logs under
~/Library/Logs/factor-rotation/; nothing here sends orders or touches repo/journal files.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq

from . import bars, caps, storage, watch
from .config import NY
from .paper import versions
from .universe import INDEX_STOCK_INFO, bar_universe

REPO = Path(__file__).resolve().parents[2]
DEFAULT_LOG_DIR = Path.home() / "Library" / "Logs" / "factor-rotation"
DEFAULT_BACKUP_DIR = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Assay backup" / "data"
DEFAULT_ENTRIES_DIR = Path("journal/paper/entries")

MAX_LOG_BYTES = 25 * 1024 * 1024     # 25 MB: flag runaway logs before they eat disk
ROTATE_LOG_BYTES = 10 * 1024 * 1024  # 10 MB: rotate launchd logs before they approach MAX_LOG_BYTES
ROTATE_LOG_KEEP = 2                  # keep up to <job>.log.1.gz .. <job>.log.<keep>.gz
LOG_TAIL_BYTES = 256 * 1024          # read at most the last 256 KB of each launchd log
WATCH_STALE = timedelta(minutes=25)  # watch runs every 5 minutes
PASS_SLOW_MINUTES = 120.0            # passes.TIMEOUT is 150 minutes
BAR_STALE_SESSIONS = 3               # behind SPY by this many trading sessions -> likely delisted/broken
CAP_STALE_DAYS = 45
BACKUP_STALE_DAYS = 4

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
_ERR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:,\d+)?\s+(ERROR|CRITICAL)\s+(\S+)\s+(.*)$")


def _finding(check: str, severity: str, key: str, title: str, detail: str, **extra) -> dict:
    item = {"check": check, "severity": severity, "key": key, "title": title, "detail": detail}
    if extra:
        item.update(extra)
    return item


# ---- check 1: watchdog & schedule (read-only) ----------------------------------------------------------------

def check_watchdog(now: datetime, watch_state: Path = watch.STATE, clock_path: Path = watch.CLOCK) -> list[dict]:
    """Run watch.py's pure read-only checks without sending alerts or mutating data/watch.json."""
    found: list[dict] = []
    for key, title, text in [
        *watch.failed_jobs(),
        *watch.stopped_clock(now),
        *watch.missing_passes(now),
        *watch.missing_close(now),
        *watch.stuck_closing(now),
        *watch.refused_quotes(now),
    ]:
        sev = "error" if key.startswith(("job:", "clock:", "close:", "closing:", "pass:")) else "warn"
        found.append(_finding("watchdog", sev, key, title, text))

    if clock_path.exists() and watch_state.exists():
        try:
            doc = json.loads(watch_state.read_text())
            checked = datetime.fromisoformat(doc["checked_at"])
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=NY)
            age = now - checked
            if age > WATCH_STALE:
                mins = int(age.total_seconds() // 60)
                found.append(_finding(
                    "watchdog", "warn", "watchdog:stale", "Watchdog check is stale",
                    f"{watch_state} was last updated {mins} minutes ago (expected every 5 min).",
                ))
        except (OSError, ValueError, KeyError):
            found.append(_finding(
                "watchdog", "warn", "watchdog:corrupt", "Watchdog state unreadable",
                f"Could not parse checked_at from {watch_state}.",
            ))
    return found


# ---- check 2: launchd logs -----------------------------------------------------------------------------------

def _read_tail_lines(path: Path, max_bytes: int = LOG_TAIL_BYTES) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # discard partial first line
        return f.read().decode("utf-8", errors="replace").splitlines()


def _line_date(line: str) -> date | None:
    m = _TS_RE.match(line)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def check_logs(now: datetime, log_dir: Path = DEFAULT_LOG_DIR, days: int = 2) -> list[dict]:
    """Scan recent launchd logs for tracebacks, ERROR/CRITICAL records, and runaway file sizes."""
    if not log_dir.is_dir():
        return []
    cutoff_dt = now - timedelta(days=days)
    cutoff_date = cutoff_dt.date()
    found: list[dict] = []

    for path in sorted(log_dir.glob("*.log")):
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_size >= MAX_LOG_BYTES:
            mb = st.st_size / (1024 * 1024)
            found.append(_finding(
                "logs", "warn", f"log:size:{path.name}", f"Large log file: {path.name}",
                f"{path} is {mb:.1f} MB (threshold {MAX_LOG_BYTES // (1024 * 1024)} MB).",
                path=str(path),
            ))
        mtime = datetime.fromtimestamp(st.st_mtime, tz=NY)
        if mtime < cutoff_dt or st.st_size == 0:
            continue

        try:
            lines = _read_tail_lines(path)
        except OSError:
            continue

        # Walk lines keeping track of the most recent timestamp seen, so old tracebacks in an appended log are skipped.
        cur_date: date | None = None
        tracebacks: list[str] = []
        app_errors: list[str] = []
        yfinance_errors = 0
        i = 0
        while i < len(lines):
            line = lines[i]
            d = _line_date(line)
            if d is not None:
                cur_date = d
            recent = (cur_date is None) or (cur_date >= cutoff_date)

            if line.startswith("Traceback (most recent call last):"):
                exc_line = ""
                j = i + 1
                while j < len(lines) and (lines[j].startswith((" ", "\t")) or not lines[j].strip()):
                    j += 1
                if j < len(lines):
                    exc_line = lines[j].strip()
                if recent:
                    tracebacks.append(exc_line or "Traceback")
                i = max(i + 1, j)
                continue

            m = _ERR_RE.match(line)
            if m and recent:
                logger_name, msg = m.group(2), m.group(3)
                if logger_name == "yfinance":
                    yfinance_errors += 1
                else:
                    app_errors.append(f"{logger_name}: {msg[:180]}")
            i += 1

        if tracebacks:
            found.append(_finding(
                "logs", "error", f"log:traceback:{path.name}", f"Traceback in {path.name}",
                f"{len(tracebacks)} traceback(s) in the last {days}d; latest: {tracebacks[-1][:200]}",
                path=str(path), count=len(tracebacks),
            ))
        if app_errors:
            found.append(_finding(
                "logs", "error", f"log:error:{path.name}", f"Errors in {path.name}",
                f"{len(app_errors)} ERROR/CRITICAL line(s) in the last {days}d; latest: {app_errors[-1]}",
                path=str(path), count=len(app_errors),
            ))
        if yfinance_errors and path.name != "bars.log":
            found.append(_finding(
                "logs", "warn", f"log:yfinance:{path.name}", f"Yahoo errors in {path.name}",
                f"{yfinance_errors} yfinance ERROR line(s) in the last {days}d.",
                path=str(path), count=yfinance_errors,
            ))
    return found


# ---- check 3: research pass logs -----------------------------------------------------------------------------

def check_passes(now: datetime, pass_logs_dir: Path = watch.PASS_LOGS, days: int = 3) -> list[dict]:
    """Check recent headless pass logs for failures, refused tool calls, and near-timeout runs."""
    if not pass_logs_dir.is_dir():
        return []
    cutoff = now - timedelta(days=days)
    found: list[dict] = []

    for path in sorted(pass_logs_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            found.append(_finding(
                "passes", "warn", f"passlog:corrupt:{path.name}", f"Unreadable pass log: {path.name}",
                f"Could not parse JSON in {path}.",
                path=str(path),
            ))
            continue
        if doc.get("shadow") or not doc.get("started"):
            continue
        try:
            started = datetime.fromisoformat(doc["started"])
            if started.tzinfo is None:
                started = started.replace(tzinfo=NY)
        except ValueError:
            continue
        if started < cutoff:
            continue

        label = path.stem
        if doc.get("status") != "running" and not doc.get("ok"):
            why = (doc.get("error") or "did not record")[:180]
            found.append(_finding(
                "passes", "error", f"passlog:failed:{label}", f"Pass failed: {label}",
                f"{path}: {why}",
                path=str(path),
            ))
        refused = doc.get("refused") or []
        if refused:
            first = str(refused[0]).replace("\n", " ")[:160]
            found.append(_finding(
                "passes", "warn", f"passlog:refused:{label}", f"Refused commands in pass {label}",
                f"{len(refused)} refused command(s) in {path}; first: {first}",
                path=str(path), count=len(refused),
            ))
        mins = doc.get("minutes")
        if isinstance(mins, (int, float)) and mins >= PASS_SLOW_MINUTES:
            found.append(_finding(
                "passes", "warn", f"passlog:slow:{label}", f"Slow pass: {label}",
                f"Took {mins:.1f} min (timeout is 150 min) in {path}.",
                path=str(path), minutes=mins,
            ))
    return found


# ---- check 4: daily bars & universe hygiene ------------------------------------------------------------------

def _parquet_max_date(path: Path) -> date | None:
    """Fast max(date) from parquet row-group stats, falling back to reading the date column."""
    try:
        pf = pq.ParquetFile(path)
    except Exception:  # noqa: BLE001
        return None
    meta = pf.metadata
    if meta is None or meta.num_rows == 0:
        return None
    schema = pf.schema_arrow
    if "date" not in schema.names:
        return None
    col_idx = schema.names.index("date")
    best: date | None = None
    have_stats = True
    for rg in range(meta.num_row_groups):
        stats = meta.row_group(rg).column(col_idx).statistics
        if stats is None or not stats.has_min_max or stats.max is None:
            have_stats = False
            break
        val = stats.max
        d = val.date() if isinstance(val, datetime) else val
        if isinstance(d, date) and (best is None or d > best):
            best = d
    if have_stats and best is not None:
        return best
    try:
        col = pq.read_table(path, columns=["date"]).column("date").to_pylist()
    except Exception:  # noqa: BLE001
        return None
    dates = [v.date() if isinstance(v, datetime) else v for v in col if v is not None]
    return max(dates) if dates else None


def _spy_cutoff_date(spy_path: Path, stale_sessions: int) -> tuple[date | None, date | None]:
    """Return (latest_spy_date, cutoff_date) where cutoff_date is `stale_sessions` trading days before latest."""
    try:
        col = pq.read_table(spy_path, columns=["date"]).column("date").to_pylist()
    except Exception:  # noqa: BLE001
        return None, None
    dates = sorted({v.date() if isinstance(v, datetime) else v for v in col if v is not None})
    if not dates:
        return None, None
    latest = dates[-1]
    idx = max(0, len(dates) - 1 - stale_sessions)
    return latest, dates[idx]


def check_bars(symbols: list[str] | None = None, data_dir: Path | None = None,
               stale_sessions: int = BAR_STALE_SESSIONS) -> list[dict]:
    """Check bar_universe() + indexes against stored daily parquet bars for missing or delisted/stale names."""
    root = data_dir if data_dir is not None else Path(storage._resolve("")[1])
    spy_path = root / bars.bars_path("SPY")
    if not spy_path.exists():
        return [_finding(
            "bars", "error", "bars:no-spy", "SPY daily bars missing",
            f"Expected {spy_path} to exist; cannot check bar freshness.",
        )]
    spy_latest, cutoff = _spy_cutoff_date(spy_path, stale_sessions)
    if spy_latest is None or cutoff is None:
        return [_finding(
            "bars", "error", "bars:empty-spy", "SPY daily bars empty or unreadable",
            f"Could not read dates from {spy_path}.",
        )]

    want = symbols if symbols is not None else sorted({*bar_universe(), *bars.INDEXES})
    missing: list[str] = []
    stale: list[tuple[str, date | None]] = []

    for sym in want:
        p = root / bars.bars_path(sym)
        if not p.exists():
            missing.append(sym)
            continue
        last = _parquet_max_date(p)
        if last is None or last <= cutoff:
            stale.append((sym, last))

    found: list[dict] = []
    if missing:
        sev = "error" if len(missing) > 20 else "warn"
        sample = ", ".join(missing[:15]) + (f" (+{len(missing) - 15} more)" if len(missing) > 15 else "")
        found.append(_finding(
            "bars", sev, "bars:missing", f"{len(missing)} universe symbol(s) missing daily bars",
            f"Missing parquet files under {root / 'bars_daily'}: {sample}",
            symbols=missing,
        ))
    if stale:
        stale.sort(key=lambda x: (x[1] or date.min, x[0]))
        sev = "error" if len(stale) > 25 else "warn"
        sources = {s: _symbol_source(s) for s, _ in stale}
        sample = ", ".join(
            f"{s} ({d.isoformat() if d else 'empty'}, {sources[s]})" for s, d in stale[:15]
        )
        if len(stale) > 15:
            sample += f" (+{len(stale) - 15} more)"
        found.append(_finding(
            "bars", sev, "bars:stale",
            f"{len(stale)} symbol(s) stale (>={stale_sessions} sessions behind SPY {spy_latest})",
            f"Likely delisted, renamed, or failing Yahoo pull: {sample}",
            symbols=[s for s, _ in stale],
            sources=sources,
        ))
    return found


def _symbol_source(symbol: str) -> str:
    """Where a universe symbol is listed, so hygiene fixes know which file owns it."""
    info = INDEX_STOCK_INFO.get(symbol)
    if info:
        idx = info.get("index")
        if idx == "foreign":
            return "foreign_stocks.json"
        if idx == "smallmid":
            return "smallmid_stocks.json"
        return "index_stocks.json"
    return "universe.py"


# ---- check 5: market caps hygiene ----------------------------------------------------------------------------

def check_caps(now: datetime, want: list[str] | None = None, cap_doc: dict | None = None,
               stale_days: int = CAP_STALE_DAYS) -> list[dict]:
    """Check journal/reference/market_caps.json for missing universe stocks or stale pull date."""
    doc = cap_doc if cap_doc is not None else caps.load()
    stored = doc.get("caps") or {}
    if not stored:
        return [_finding("caps", "warn", "caps:empty", "Market caps file missing or empty",
                         f"Run `uv run fr caps` to populate {caps.PATH}.")]
    expected = want if want is not None else caps.names()
    missing = sorted(s for s in expected if s not in stored)
    found: list[dict] = []
    if missing:
        sample = ", ".join(missing[:15]) + (f" (+{len(missing) - 15} more)" if len(missing) > 15 else "")
        found.append(_finding(
            "caps", "warn", "caps:missing", f"{len(missing)} stock(s) missing market caps",
            f"Not in {caps.PATH}: {sample}",
            symbols=missing,
        ))
    as_of = doc.get("as_of")
    if as_of:
        try:
            age = (now.date() - date.fromisoformat(as_of)).days
            if age > stale_days:
                found.append(_finding(
                    "caps", "warn", "caps:stale", f"Market caps are {age} days old",
                    f"{caps.PATH} was last refreshed on {as_of} (threshold {stale_days}d). Run `uv run fr caps`.",
                ))
        except ValueError:
            pass
    return found


# ---- check 6: recent entry warnings --------------------------------------------------------------------------

# Routine trading-rule outcomes recorded in entries/*.json warnings that aren't operational bugs.
_ROUTINE_ENTRY_SUBSTRINGS = (
    "spread wider than",
    "intraday exit only partially filled; remaining shares will close at the close job",
    "so the trade queues for 8:35 AM CT",
    "so the whole trade waits for the spread to tighten",
    "not chasing",
)


def check_entries(now: datetime, entries_dir: Path = DEFAULT_ENTRIES_DIR, days: int = 3) -> list[dict]:
    """Surface operational execution/quote warnings in recent journal/paper/entries/*.json runs."""
    if not entries_dir.is_dir():
        return []
    cutoff = now.date() - timedelta(days=days)
    counts: dict[str, int] = {}
    for path in sorted(entries_dir.glob("*.json")):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if day < cutoff:
            continue
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for run in doc.get("runs") or []:
            for w in run.get("warnings") or []:
                text = str(w).strip()
                if not text or any(s in text for s in _ROUTINE_ENTRY_SUBSTRINGS):
                    continue
                counts[text] = counts.get(text, 0) + 1
    if not counts:
        return []
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    lines = "; ".join(f"{w} ({n}x)" for w, n in top[:5])
    if len(top) > 5:
        lines += f" (+{len(top) - 5} more unique)"
    return [_finding(
        "entries", "warn", "entries:warnings",
        f"{sum(counts.values())} order-job warning(s) across last {days}d",
        lines,
        warnings=dict(top[:10]),
    )]


# ---- check 7: iCloud backup freshness ------------------------------------------------------------------------

def check_backup(now: datetime, backup_dir: Path = DEFAULT_BACKUP_DIR, data_dir: Path = Path("data"),
                 max_age_days: int = BACKUP_STALE_DAYS) -> list[dict]:
    """If the macOS iCloud backup folder exists, verify nightly rsync has updated it recently."""
    if not backup_dir.is_dir():
        return []
    target = backup_dir / "bars_daily" if (backup_dir / "bars_daily").is_dir() else backup_dir
    src = data_dir / "bars_daily" if (data_dir / "bars_daily").is_dir() else data_dir
    try:
        bak_files = [p.stat().st_mtime for p in target.iterdir() if not p.name.startswith(".")]
        src_files = [p.stat().st_mtime for p in src.iterdir() if not p.name.startswith(".")]
    except OSError:
        return []
    if not src_files:
        return []
    if not bak_files:
        return [_finding("backup", "warn", "backup:empty", "iCloud backup folder is empty",
                         f"{target} has no backed-up files while {src} has {len(src_files)}.")]
    lag_days = (max(src_files) - max(bak_files)) / 86400.0
    if lag_days > max_age_days:
        return [_finding(
            "backup", "warn", "backup:stale", f"iCloud data backup is {lag_days:.1f} days behind",
            f"Newest file in {target} lags {src} by {lag_days:.1f} days (threshold {max_age_days}d).",
        )]
    return []


# ---- check 8: optional unit tests ----------------------------------------------------------------------------

def check_tests(repo: Path = REPO) -> list[dict]:
    """Run the unit test suite when requested (`fr ops check --tests`)."""
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=repo, capture_output=True, text=True, timeout=300,
    )
    if proc.returncode == 0:
        return []
    tail = "\n".join((proc.stderr or proc.stdout).splitlines()[-12:])
    return [_finding("tests", "error", "tests:failed", "Unit tests failed", tail)]


# ---- aggregate check -----------------------------------------------------------------------------------------

def check(now: datetime | None = None, days: int = 2, run_tests: bool = False,
          log_dir: Path = DEFAULT_LOG_DIR, pass_logs_dir: Path = watch.PASS_LOGS,
          entries_dir: Path = DEFAULT_ENTRIES_DIR, backup_dir: Path = DEFAULT_BACKUP_DIR,
          data_dir: Path | None = None) -> dict:
    """Run every read-only ops check and return a structured report."""
    now = now or datetime.now(NY)
    checks_run = ["watchdog", "logs", "passes", "bars", "caps", "entries", "backup"]
    findings = [
        *check_watchdog(now),
        *check_logs(now, log_dir=log_dir, days=days),
        *check_passes(now, pass_logs_dir=pass_logs_dir, days=max(days, 3)),
        *check_bars(data_dir=data_dir),
        *check_caps(now),
        *check_entries(now, entries_dir=entries_dir, days=max(days, 3)),
        *check_backup(now, backup_dir=backup_dir, data_dir=data_dir or Path("data")),
    ]
    if run_tests:
        checks_run.append("tests")
        findings.extend(check_tests())

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warn")
    return {
        "ok": len(findings) == 0,
        "checked_at": now.isoformat(timespec="seconds"),
        "summary": {"errors": errors, "warnings": warnings, "checks_run": checks_run},
        "findings": findings,
    }


def format_report(rep: dict) -> str:
    s = rep["summary"]
    status = "OK" if rep["ok"] else f"ATTENTION ({s['errors']} error(s), {s['warnings']} warning(s))"
    lines = [f"Assay ops check: {status}  [{rep['checked_at']}]"]
    if not rep["findings"]:
        lines.append(f"All clean across: {', '.join(s['checks_run'])}.")
        return "\n".join(lines)
    for f in rep["findings"]:
        tag = "ERR " if f["severity"] == "error" else "WARN"
        lines.append(f"  [{tag}] ({f['check']}) {f['title']}")
        for dline in f["detail"].splitlines():
            lines.append(f"         {dline}")
    return "\n".join(lines)


# ---- pre-PR guardrail (`fr ops guard`) -----------------------------------------------------------------------

def _protected_prefixes() -> tuple[str, ...]:
    """Paths an autonomous ops PR must never touch: versions.py SYSTEM parts + broker/safety/intent/journal."""
    system_paths = [p for parts in (versions.PARTS, versions.SMALLCAP_PARTS) for k in ("skill", "prompts", "sizing") for p in parts.get(k, [])]
    extra = [
        "src/factor_rotation/paper/broker.py",
        "src/factor_rotation/paper/versions.py",
        "PROJECT.md",
        "journal",
    ]
    return tuple(dict.fromkeys([*system_paths, *extra]))


def _screen_parts() -> tuple[tuple[str, ...], tuple[str, ...]]:
    screen_all = [*versions.PARTS.get("screen", []), *versions.SMALLCAP_PARTS.get("screen", [])]
    code = tuple(p for p in screen_all if not p.endswith(".json"))
    data = tuple(p for p in screen_all if p.endswith(".json"))
    return code, data


def _matches_prefix(path: str, prefix: str) -> bool:
    norm = path.lstrip("./").rstrip("/")
    pref = prefix.lstrip("./").rstrip("/")
    return norm == pref or norm.startswith(pref + "/")


def _is_env_file(path: str) -> bool:
    name = Path(path).name
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def _git_changes(base: str, repo: Path = REPO) -> tuple[list[str], int]:
    """Return (changed_and_untracked_files, total_added_plus_removed_lines) against `base`."""
    proc = subprocess.run(
        ["git", "diff", "--numstat", base],
        cwd=repo, capture_output=True, text=True, check=True, timeout=30,
    )
    files: list[str] = []
    total_lines = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, removed, path = parts[0], parts[1], parts[-1]
        files.append(path)
        if added.isdigit():
            total_lines += int(added)
        if removed.isdigit():
            total_lines += int(removed)
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=repo, capture_output=True, text=True, check=True, timeout=30,
    )
    seen = set(files)
    for path in untracked.stdout.splitlines():
        if path and path not in seen:
            files.append(path)
            seen.add(path)
            try:
                total_lines += sum(1 for _ in (repo / path).open("rb"))
            except OSError:
                pass
    return sorted(files), total_lines


def guard(base: str = "origin/main", allow_screen: bool = False, max_lines: int = 250,
          repo: Path = REPO, files: list[str] | None = None, changed_lines: int | None = None) -> dict:
    """Verify a branch/working diff stays inside autonomous ops boundaries before opening a PR."""
    if files is None or changed_lines is None:
        g_files, g_lines = _git_changes(base, repo=repo)
        files = g_files if files is None else files
        changed_lines = g_lines if changed_lines is None else changed_lines

    protected = _protected_prefixes()
    screen_code, universe_data = _screen_parts()
    violations: list[str] = []
    notes: list[str] = []

    for f in files:
        if _is_env_file(f):
            violations.append(f"protected secret file: {f}")
            continue
        hit = next((p for p in protected if _matches_prefix(f, p)), None)
        if hit is not None:
            violations.append(f"protected path ({hit}): {f}")
            continue
        if any(_matches_prefix(f, p) for p in screen_code):
            if allow_screen:
                notes.append(f"screen code modified (allowed via --allow-screen): {f}")
            else:
                violations.append(f"screen code requires --allow-screen: {f}")
            continue
        if any(_matches_prefix(f, p) for p in universe_data):
            notes.append(f"universe list modified (changes screen hash, not SYSTEM): {f}")

    if max_lines > 0 and changed_lines > max_lines:
        violations.append(f"diff size {changed_lines} lines exceeds ops cap of {max_lines} lines")

    return {
        "ok": len(violations) == 0,
        "base": base,
        "files": files,
        "changed_lines": changed_lines,
        "violations": violations,
        "notes": notes,
    }


def format_guard(res: dict) -> str:
    status = "PASS" if res["ok"] else "BLOCKED"
    lines = [f"Ops guard: {status} ({len(res['files'])} file(s), {res['changed_lines']} line(s) vs {res['base']})"]
    for v in res["violations"]:
        lines.append(f"  [BLOCK] {v}")
    for n in res["notes"]:
        lines.append(f"  [NOTE]  {n}")
    return "\n".join(lines)


def _load_dotenv_fr(env_path: Path = REPO / ".env") -> None:
    """Load FR_* settings from .env when not already set (matches deploy/run.sh for runs outside launchd)."""
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text()
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k.startswith("FR_") and k not in os.environ:
            os.environ[k] = v


def notify(title: str, text: str, env_path: Path = REPO / ".env") -> bool:
    """Send a concise ops notification via watch.py's configured channels (Telegram / ntfy / macOS).
    Never include account numbers, positions, or dollar amounts."""
    _load_dotenv_fr(env_path)
    return watch.send(title, text)


# ---- launchd log rotation (`fr ops rotate-logs`) -------------------------------------------------------------

def rotate_logs(log_dir: Path = DEFAULT_LOG_DIR, max_bytes: int = ROTATE_LOG_BYTES,
                keep: int = ROTATE_LOG_KEEP) -> dict:
    """Rotate oversized launchd `*.log` files into gzipped `.1.gz`..`.<keep>.gz` archives.

    Safe with launchd's `StandardOutPath`/`StandardErrorPath`: renaming `<job>.log` lets any in-flight process
    finish writing to the renamed inode while the next launchd invocation creates a fresh `<job>.log`.
    """
    rotated: list[dict] = []
    if not log_dir.is_dir() or max_bytes <= 0:
        return {"log_dir": str(log_dir), "max_bytes": max_bytes, "keep": keep, "rotated": rotated}

    pid = os.getpid()
    for path in sorted(log_dir.glob("*.log")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size < max_bytes:
            continue

        stage = path.with_name(f".{path.name}.rotating.{pid}")
        try:
            path.replace(stage)
        except OSError:
            continue

        if keep <= 0:
            stage.unlink(missing_ok=True)
            rotated.append({"name": path.name, "bytes": size, "archive": None, "archive_bytes": 0})
            continue

        tmp_gz = path.with_name(f".{path.name}.1.gz.{pid}")
        try:
            with stage.open("rb") as src, gzip.open(tmp_gz, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, length=65536)
            path.with_name(f"{path.name}.{keep}.gz").unlink(missing_ok=True)
            for idx in range(keep - 1, 0, -1):
                older = path.with_name(f"{path.name}.{idx}.gz")
                if older.exists():
                    older.replace(path.with_name(f"{path.name}.{idx + 1}.gz"))
            dest = path.with_name(f"{path.name}.1.gz")
            tmp_gz.replace(dest)
            stage.unlink(missing_ok=True)
            rotated.append({
                "name": path.name,
                "bytes": size,
                "archive": dest.name,
                "archive_bytes": dest.stat().st_size,
            })
        except Exception:
            tmp_gz.unlink(missing_ok=True)
            if stage.exists() and not path.exists():
                try:
                    stage.replace(path)
                except OSError:
                    pass
            raise

    return {"log_dir": str(log_dir), "max_bytes": max_bytes, "keep": keep, "rotated": rotated}


def format_rotation(res: dict) -> str:
    if not res["rotated"]:
        mb = res["max_bytes"] / (1024 * 1024)
        return f"log rotation: no logs over {mb:g} MB in {res['log_dir']}"
    bits = []
    for r in res["rotated"]:
        orig_mb = r["bytes"] / (1024 * 1024)
        if r["archive"]:
            arch_mb = r["archive_bytes"] / (1024 * 1024)
            bits.append(f"{r['name']} ({orig_mb:.1f} MB -> {r['archive']} {arch_mb:.1f} MB)")
        else:
            bits.append(f"{r['name']} ({orig_mb:.1f} MB dropped)")
    return "rotated logs: " + ", ".join(bits)
