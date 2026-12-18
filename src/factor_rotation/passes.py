"""The swing book's research passes run as background jobs, outside the Claude app: `fr pass night`.

Each pass is Claude Code run headless on the prompt in deploy/passes/<name>.md, signed in with the token in
.env (FR_CLAUDE_TOKEN, from `claude setup-token`). The run can read files, search the web, spawn research
agents and run only the commands listed here; everything else is refused, whatever the Mac's own Claude
settings allow. Drafts go in data/pass-drafts/.

`--shadow` is the trial mode: the pass works on a copy of the journal in data/shadow-journal and records
there with orders off, so a prompt change can be tried without touching the real record.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import journal, profiles, storage, timestamp, transcripts
from .config import NY  # importing config also loads FR_* settings from .env, the token among them

log = logging.getLogger(__name__)

MODEL, EFFORT = "claude-fable-5-2", "high"   # the pass itself; its agents run on Sonnet 5.5 at medium (the skill, "Models")
TIMEOUT = 150 * 60   # a pass researches every candidate: an hour to an hour and a half, sometimes more
AGENT_MODEL = "claude-sonnet-5-5"   # the default for any agent the pass starts without naming a model
AGENT_EFFORT = "medium"   # what the skill tells the judge to start every agent with; stamped on verdicts (versions.py)
# Claude Code gives a headless run 200 web searches, shared by every agent in it: eight a name on 2026-11-16, when
# nearly every agent ran out. This many lets 40 names have 40 or more each (CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION).
WEB_SEARCHES = 2500
PROMPTS = Path("deploy/passes")
DRAFTS = profiles.active().drafts_path
SHADOW = Path("data/shadow-journal")
LOGS = profiles.active().logs_path
APP_BUILDS = Path.home() / "Library" / "Application Support" / "Claude" / "claude-code"
READING = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Agent", "Skill",
           f"Write({DRAFTS}/**)", f"Edit({DRAFTS}/**)", "Bash(uv run fr trading-day)", "Bash(uv run fr paper desk)",
           "Bash(uv run fr quotes:*)", "Bash(uv run fr edgar read:*)", "Bash(uv run fr paper packet:*)"]
# Programmatic guard enforcing Folder 2 isolation (uninfluenced judge) and secret protection in headless passes.
DISALLOWED = [
    "Read(.env)", "Read(.env.*)", "Grep(.env)", "Grep(.env.*)", "Glob(.env*)",
    "Read(**/lessons.md)", "Grep(**/lessons.md)",
    "Read(**/paper/side/**)", "Grep(**/paper/side/**)", "Glob(**/paper/side/**)",
    "Read(**/paper/options/**)", "Grep(**/paper/options/**)", "Glob(**/paper/options/**)",
    "Read(**/paper/postmortems/**)", "Grep(**/paper/postmortems/**)", "Glob(**/paper/postmortems/**)",
    "Read(**/journal/archive/**)", "Grep(**/journal/archive/**)", "Glob(**/journal/archive/**)",
    "Read(**/research/agents/**)", "Grep(**/research/agents/**)", "Glob(**/research/agents/**)",
    "Read(**/research/transcripts/**)", "Grep(**/research/transcripts/**)", "Glob(**/research/transcripts/**)",
    # The verdict table (paper/dataset.py) carries every result: owner-only, like learn's scorecard.
    "Read(**/journal/dataset/**)", "Grep(**/journal/dataset/**)", "Glob(**/journal/dataset/**)",
    # Each verdict's bid and ask after the pass (paper/spreads.py): a record for scoring, not for the judge.
    "Read(**/paper/spreads/**)", "Grep(**/paper/spreads/**)", "Glob(**/paper/spreads/**)",
    # Every hit of every screen, listed or not (screen.write_hits, paper/hits.py), and the market values (caps.py):
    # records for scoring. The judge sees the list the screen gives it and nothing the list left out.
    "Read(**/screens/hits/**)", "Grep(**/screens/hits/**)", "Glob(**/screens/hits/**)",
    "Read(**/screens/delta/**)", "Grep(**/screens/delta/**)", "Glob(**/screens/delta/**)",
    "Read(**/research/delta/**)", "Grep(**/research/delta/**)", "Glob(**/research/delta/**)",
    # The organisation's working files (org.py: reports, scorecards, the lab's results) and the replay lab's own
    # outcomes. Departments read results; a pass never does.
    "Read(**/data/org/**)", "Grep(**/data/org/**)", "Glob(**/data/org/**)",
    # The audit of the verdict table (paper/audit.py) and what it keeps: every result, with more worked out from it.
    "Read(**/data/audits/**)", "Grep(**/data/audits/**)", "Glob(**/data/audits/**)",
    "Bash(uv run fr audit*)", "Bash(*fr audit*)",
    "Read(**/data/replays/**)", "Grep(**/data/replays/**)", "Glob(**/data/replays/**)",
    "Read(**/market_caps.json)", "Grep(**/market_caps.json)",
    "Read(**/market_caps_past.json)", "Grep(**/market_caps_past.json)",
    "Bash(uv run fr paper dataset*)", "Bash(*fr paper dataset*)",
    "Bash(uv run fr paper learn*)", "Bash(*fr paper learn*)",
    "Bash(uv run fr paper holds*)", "Bash(*fr paper holds*)",
    "Bash(uv run fr paper side*)", "Bash(*fr paper side*)",
    "Bash(uv run fr paper enter*)", "Bash(*fr paper enter*)",
    "Bash(uv run fr paper close*)", "Bash(*fr paper close*)",
    "Bash(uv run fr paper sync*)", "Bash(*fr paper sync*)",
]
# What each pass may run on top of the reading tools. Each leaves the session's proposals file rewritten
# (paper/daily.py). Headless since 2026-11-16 so the judge is always Fable 5.2 at high effort: a pass scheduled in
# the Claude app runs on whatever model the app is set to. "late" is a second night pass, by hand (`fr pass late`).
PASSES = {slot: {"prompt": f"swing-{'late' if slot.startswith('late') else slot}.md", "allow": [
    f"Bash(uv run fr screen --live {slot})", f"Bash(uv run fr paper judge {slot})",
    f"Bash(uv run fr paper propose {DRAFTS}/{slot}.json)",
    f"Bash(uv run fr paper postmortem {DRAFTS}/postmortem.json)", "Bash(uv run fr paper depth)",
    "Bash(uv run fr paper hedges:*)", "Bash(uv run fr paper status)"]}
          for slot in ("night", "late", "late2", "late3", "late4", "morning", "midday")}
HEADLESS = f"""

Running as a background job, not in the Claude app (the owner's setup, 2026-11-16; v8 live screen + jury judge 2026-12-07; v9 Meridian judge 2026-12-08):
- You orchestrate the pass on Fable 5.2 at high effort (open-trade reviews, post-mortems, depth check, recording). Start every research agent with the Agent tool's `model: "sonnet"`
  and `effort: "medium"`, one name to an agent, as the skill says.
- After `uv run fr paper depth` (and any thin-name second round), run `uv run fr paper judge <pass>` (v9 jury, `meridian_v9` rubric: 3 parallel Sonnet 5.5 medium ballots in forward/shuffled/reverse order, pure 3/3 unanimous TAKE consensus, point-in-time Meridian primary data (FRED credit and VIX/VXV regime, SF1 financials, offerings and distress filings), Market Context essay, 5m microstructure + 5y regime, 2,400-char lean reports). It writes `{DRAFTS}/<pass>-judged.json`. Merge its `proposals` intact with your `market` quotes and `reviews` into `{DRAFTS}/<pass>.json`, then record with `uv run fr paper propose {DRAFTS}/<pass>.json`.
- The working directory is already the repository root. Run every `uv run fr ...` command directly without prefixing
  `cd ... &&` (chained `cd` commands are refused by the tool allowlist).
- There is no IBKR connector here. Take market numbers from `uv run fr quotes` (for example
  `uv run fr quotes SPY QQQ IWM ^VIX ^TNX CL=F ES=F NQ=F`), Yahoo prices.
- Write every draft under `{DRAFTS}/`: the pass's draft as `{DRAFTS}/<pass>.json` (night.json, late.json, morning.json
  or midday.json) and post-mortems as `{DRAFTS}/postmortem.json`. Those are the only paths the record commands accept.
- The research note goes in `$FR_JOURNAL_DIR/research/<session>-<pass>.md`; FR_JOURNAL_DIR is set for you.
  Never run `fr paper learn` or read/edit `journal/paper/lessons.md`: scorecards and lessons are owner-only while the repository builds. Commands not listed for this pass are refused.
"""

# Put before the late pass's prompt when the session already has one.
AGAIN = """This session already has a late pass recorded, so this run's pass name is `{name}`. Wherever the text below or
the skill says `late` as a pass name, use `{name}`: `uv run fr screen --live {name}`, `"pass": "{name}"` in the draft,
the draft file `{name}.json`, and the note `<session>-{name}.md`. Everything else said of the late pass holds.

"""


def binary() -> str | None:
    """Claude Code on the PATH, or the newest copy the desktop app keeps."""
    if found := shutil.which("claude"):
        return found
    builds = sorted(APP_BUILDS.glob("*/*/claude.app/Contents/MacOS/claude"),
                    key=lambda p: [int(x) for x in re.findall(r"\d+", p.parts[-6])])
    return str(builds[-1]) if builds else None


def _shadow_journal() -> Path:
    """A fresh copy of the journal for a trial run."""
    if SHADOW.exists():
        shutil.rmtree(SHADOW)
    shutil.copytree(journal.JOURNAL, SHADOW)
    return SHADOW


def _is_recorded(root: Path, session, name: str) -> bool:
    """True when `name` is already recorded in `proposals/<session>.json` under `root`."""
    path = root / "paper" / "proposals" / f"{session}.json"
    if not path.exists():
        return False
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return any(p.get("pass") == name for p in doc.get("passes", []))


def run(name: str, shadow: bool = False) -> dict:
    """Run a pass, telling the owner's phone when a real one starts and at once if it fails (watch.py, since
    2026-11-17, the owner's request). A shadow run or an already-recorded pass says nothing."""
    from . import watch
    from .config import CT
    from .paper import proposals

    if shadow:
        return _run(name, shadow)
    now = datetime.now(NY)
    # Idempotency guard BEFORE sending a phone alert or spending tokens on a duplicate run.
    if name != "late":
        try:
            sess = proposals.pass_session(name, now)
            if _is_recorded(journal.JOURNAL, sess, name):
                leaves = f"paper/proposals/{sess}.json"
                return {"pass": name, "ok": True, "already_recorded": True, "shadow": False,
                        "started": now.isoformat(timespec="seconds"), "minutes": 0.0,
                        "recorded": str(journal.JOURNAL / leaves), "message": f"The {name} pass for {sess} is already recorded."}
        except ValueError:
            pass
    prof = profiles.active()
    pfx = prof.alert_prefix
    start = datetime.now(CT)
    label = "late" if name.startswith("late") else name
    watch.send(f"{pfx}{label.capitalize()} pass started", f"The {pfx.lower()}{label} pass started at {start:%-I:%M %p} CT. It usually takes 15 to 90 minutes.")
    try:
        out = _run(name, shadow)
    except Exception as e:
        out = {"pass": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    took = round((datetime.now(CT) - start).total_seconds() / 60)
    if out.get("ok"):
        if not out.get("already_recorded"):
            tail = "its takes go to the order job now." if prof.live_orders else "shadow marks and IBKR spreads are being recorded."
            watch.send(f"{pfx}{label.capitalize()} pass recorded", f"The {pfx.lower()}{label} pass recorded after {took} minutes; {tail}")
    else:
        why = out.get("error") or "it ended without recording its verdicts"
        watch.send(f"{pfx}{label.capitalize()} pass FAILED", f"The {pfx.lower()}{label} pass that started at {start:%-I:%M %p} CT failed after {took} minutes: {why[:200]}. Log: {prof.logs_dir}.")
    return out


def _keep(session_id: str | None, root: Path, label: str) -> str | None:
    """Copy the judge's own record of the pass into the journal (transcripts.py), where the pass's own commit picks it up (timestamp.py).
    Whatever goes wrong here, the pass itself has already run: say so in the log and carry on."""
    try:
        source = transcripts.find(session_id)
        if not source:
            return None
        dest = root / transcripts.DIR / f"{label}.jsonl.gz"
        session, _, name = label.rpartition("-")
        transcripts.archive(source, dest, {"session": session, "pass": name, "session_id": session_id, "code": transcripts.code_version()})
        return str(dest)
    except Exception as e:   # noqa: BLE001
        log.warning("could not keep the pass transcript: %s: %s", type(e).__name__, e)
        return None


TRANSIENT_RETRY_MAX_MIN = 3.0           # retry once if Claude Code crashes/fails quickly without recording
TRANSIENT_STARTUP_RETRY_MAX_MIN = 10.0  # retry once if a <=1-turn, 0-agent API/DNS startup failure took >3m in SDK backoff
TRANSIENT_RETRY_WAIT = 30               # seconds before retrying a quick crash


def _should_retry_error(reply: dict, elapsed_min: float) -> bool:
    """Retry a first-attempt `is_error` pass when it failed quickly, or never got past turn 1 with zero agents."""
    if elapsed_min < TRANSIENT_RETRY_MAX_MIN:
        return True
    turns = reply.get("num_turns")
    agents = (reply.get("subagent_stats") or {}).get("spawned")
    return (
        elapsed_min < TRANSIENT_STARTUP_RETRY_MAX_MIN
        and turns is not None
        and int(turns) <= 1
        and not int(agents or 0)
    )


def _run(name: str, shadow: bool = False) -> dict:
    from .paper import proposals

    prof = profiles.active()
    drafts_dir = DRAFTS if DRAFTS != Path("data/pass-drafts") or prof.name == "swing" else prof.drafts_path
    logs_dir = LOGS if LOGS != Path("data/pass-logs") or prof.name == "swing" else prof.logs_path
    now = datetime.now(NY)
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{now.date()}-{name}{'-shadow' if shadow else ''}.json"

    def fail(error: str) -> dict:
        out = {"pass": name, "ok": False, "shadow": shadow, "started": now.isoformat(timespec="seconds"),
               "minutes": round((datetime.now(NY) - now).total_seconds() / 60, 1), "error": error}
        if not shadow:
            storage.atomic_write_text(log_path, json.dumps(out, indent=1) + "\n")
        return out

    if name not in prof.slots:
        return fail(f"pass {name!r} is not enabled for profile {prof.name!r} (allowed: {', '.join(prof.slots)})")
    if name == "late":   # a late pass can run more than once a session: each run takes the next free name
        try:
            name = proposals.next_late(now)
            log_path = logs_dir / f"{now.date()}-{name}{'-shadow' if shadow else ''}.json"
        except ValueError as e:
            return fail(str(e))
    spec = PASSES[name]
    prompt_file = PROMPTS / f"{prof.prompt_prefix}-{'late' if name.startswith('late') else name}.md"
    if not prompt_file.exists():
        prompt_file = PROMPTS / spec["prompt"]
    exe, token = binary(), os.environ.get("FR_CLAUDE_TOKEN")
    if not exe or not token:
        return fail("Claude Code not found" if not exe else "FR_CLAUDE_TOKEN is not set in .env")
    try:
        session = proposals.pass_session(name, now)   # a pass leaves the proposals file of the session it is for
    except ValueError as e:
        return fail(f"not the time for a {name} pass: {e}")
    leaves = f"paper/proposals/{session}.json"
    root = _shadow_journal() if shadow else journal.JOURNAL
    if not shadow and _is_recorded(root, session, name):
        return {"pass": name, "ok": True, "already_recorded": True, "shadow": shadow,
                "started": now.isoformat(timespec="seconds"), "minutes": 0.0, "recorded": str(root / leaves)}
    drafts_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token, "FR_PROFILE": prof.name,
           "FR_JOURNAL_DIR": str(root.resolve()),
           "FR_JUDGE_MODEL": MODEL, "FR_JUDGE_EFFORT": EFFORT, "CLAUDE_CODE_SUBAGENT_MODEL": AGENT_MODEL,
           "FR_AGENT_EFFORT": AGENT_EFFORT,
           "CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION": str(WEB_SEARCHES),
           # The owner's Claude auto-memory for this project was being put in front of the judge and every research
           # agent (found 2026-11-27): notes on results and past trades. A pass reads none of it.
           "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
           **({"FR_PAPER_SEND": "0"} if (shadow or not prof.live_orders) else {})}
    extra_reading: list[str] = []
    if prof.name != "swing":
        extra_reading = [
            f"Write({drafts_dir}/**)", f"Edit({drafts_dir}/**)",
            f"Read({prof.packets_path}/**)", f"Read({root}/**)",
        ]
    reading_tools = [*READING, *extra_reading]
    allow_tools = [
        f"Bash(uv run fr screen --live {name})", f"Bash(uv run fr paper judge {name})",
        f"Bash(uv run fr paper propose {drafts_dir}/{name}.json)",
        f"Bash(uv run fr paper postmortem {drafts_dir}/postmortem.json)", "Bash(uv run fr paper depth)",
        "Bash(uv run fr paper hedges:*)", "Bash(uv run fr paper status)",
    ]
    writes = [f"Write(/{root.resolve()}/research/**)", f"Edit(/{root.resolve()}/research/**)"]   # "//" marks an absolute path
    cmd = [exe, "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "json", "--permission-mode", "dontAsk",
           "--allowedTools", *reading_tools, *allow_tools, *writes,
           "--disallowedTools", *DISALLOWED]
    headless_text = HEADLESS.replace("data/pass-drafts", str(drafts_dir)) if str(drafts_dir) != "data/pass-drafts" else HEADLESS
    prompt = prompt_file.read_text() + headless_text
    if name in proposals.LATE[1:]:
        prompt = AGAIN.format(name=name) + prompt

    # Write a running sentinel immediately so watch.py knows the pass started and tracks its PID.
    storage.atomic_write_text(log_path, json.dumps({
        "pass": name, "session": session.isoformat(), "shadow": shadow, "status": "running",
        "pid": os.getpid(), "started": now.isoformat(timespec="seconds"),
    }, indent=1) + "\n")

    for attempt in (1, 2):
        done = None
        attempt_start = datetime.now(NY)
        try:
            done = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT, env=env)
            reply = json.loads(done.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            elapsed = (datetime.now(NY) - attempt_start).total_seconds() / 60
            if attempt == 1 and elapsed < TRANSIENT_RETRY_MAX_MIN and not _is_recorded(root, session, name):
                try:
                    proposals.pass_session(name, datetime.now(NY))
                    log.warning("pass_quick_crash_retry pass=%s attempt=1 error=%r", name, e)
                    time.sleep(TRANSIENT_RETRY_WAIT)
                    continue
                except ValueError:
                    pass
            stderr_tail = (getattr(done, "stderr", "") or getattr(e, "stderr", "") or "")[-400:].strip()
            out = {"pass": name, "session": session.isoformat(), "ok": False, "shadow": shadow,
                   "started": now.isoformat(timespec="seconds"),
                   "minutes": round((datetime.now(NY) - now).total_seconds() / 60, 1),
                   "error": repr(e)[:300], **({"stderr": stderr_tail} if stderr_tail else {})}
            if not shadow and _is_recorded(root, session, name):   # it recorded and then hung: the record still goes out
                out["committed"] = timestamp.commit(session, name, root)
                _post_pass_archive(session, name)
            storage.atomic_write_text(log_path, json.dumps(out, indent=1) + "\n")
            return out
        recorded = _is_recorded(root, session, name)
        elapsed = (datetime.now(NY) - attempt_start).total_seconds() / 60
        if attempt == 1 and reply.get("is_error") and not recorded and _should_retry_error(reply, elapsed):
            try:
                proposals.pass_session(name, datetime.now(NY))
                log.warning("pass_quick_error_retry pass=%s attempt=1 result=%r", name, str(reply.get("result"))[:120])
                time.sleep(TRANSIENT_RETRY_WAIT)
                continue
            except ValueError:
                pass
        out = {"pass": name, "session": session.isoformat(), "shadow": shadow, "started": now.isoformat(timespec="seconds"),
               "minutes": round((datetime.now(NY) - now).total_seconds() / 60, 1),
               "ok": recorded and not reply.get("is_error"), "recorded": str(root / leaves) if recorded else None,
               "turns": reply.get("num_turns"), "agents": (reply.get("subagent_stats") or {}).get("spawned"),
               "refused": [f"{d.get('tool_name')}: {str(d.get('tool_input'))[:120]}" for d in reply.get("permission_denials", [])],
               "message": reply.get("result"), "transcript": _keep(reply.get("session_id"), root, f"{session}-{name}")}
        if recorded and not shadow:
            # The record goes to GitHub now, not at the nightly job, so the public history shows the verdicts
            # before their outcomes (timestamp.py). After _keep, so the judge's transcript is in the same commit.
            out["committed"] = timestamp.commit(session, name, root)
            _post_pass_archive(session, name)
        storage.atomic_write_text(log_path, json.dumps(out, indent=1) + "\n")
        return out
    raise RuntimeError("unreachable")


def _post_pass_archive(session, slot: str) -> None:
    """Best-effort post-pass archival: shadow marks/spreads (for shadow-scored profiles like smallcap),
    5m microstructure, options IV, and optional v8_jury shadow.

    Runs strictly AFTER live verdicts are recorded and committed, and never fails a pass.
    """
    prof = profiles.active()
    sess_str = session.isoformat()
    if not prof.live_orders:
        try:
            from .paper import entries
            entries.record_shadow_marks(session, slot)
        except Exception as e:  # noqa: BLE001
            log.warning("post_pass_shadow_marks_failed session=%s slot=%s error=%r", sess_str, slot, e)
        try:
            import asyncio
            from .paper import spreads
            asyncio.run(spreads.keep())
        except Exception as e:  # noqa: BLE001
            log.warning("post_pass_shadow_spreads_failed session=%s slot=%s error=%r", sess_str, slot, e)
        try:
            from .paper import side
            side.record()
        except Exception as e:  # noqa: BLE001
            log.warning("post_pass_shadow_side_failed session=%s slot=%s error=%r", sess_str, slot, e)
    try:
        from .paper import features
        features.extract_pass_features(sess_str, slot)
    except Exception as e:  # noqa: BLE001
        log.warning("post_pass_features_failed session=%s slot=%s error=%r", sess_str, slot, e)
    if os.environ.get("FR_ARCHIVE_OPTIONS", "1") != "0":
        try:
            from .paper import options
            options.record(session, slot=slot)
        except Exception as e:  # noqa: BLE001
            log.warning("post_pass_options_failed session=%s slot=%s error=%r", sess_str, slot, e)
    # v8_jury is now live in `fr paper judge` (since v8, 2026-12-07); keep shadow opt-in via FR_SHADOW_V8_JURY=1.
    if os.environ.get("FR_SHADOW_V8_JURY", "0") == "1":
        try:
            from .paper import jury
            jury.run_shadow_jury(sess_str, slot)
        except Exception as e:  # noqa: BLE001
            log.warning("post_pass_shadow_v8_jury_failed session=%s slot=%s error=%r", sess_str, slot, e)
