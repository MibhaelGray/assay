"""Install the project's schedule on a Mac as launchd agents.

The schedule is written in New York time and holds whatever time zone the Mac is set to. launchd's own calendar
goes by the Mac's zone (and keeps a stale one after the zone changes), so the timed jobs are installed with no
calendar: the `clock` job (clock.py) runs every 30 seconds and starts each one when its New York time comes.
Each job starts deploy/run.sh with /bin/bash, and the script keeps the Mac awake until it finishes. Keep the repo outside ~/Documents, which launchd jobs can't read without Full Disk Access.
Logs go to ~/Library/Logs/factor-rotation/<job>.log.

    python3 deploy/launchd/install.py              # install or reinstall every job
    python3 deploy/launchd/install.py pass-night   # only the jobs named; reinstalling stops a job that is running
    python3 deploy/launchd/install.py --dry-run    # print the plists, change nothing
    python3 deploy/launchd/install.py --uninstall
"""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AGENTS = Path.home() / "Library" / "LaunchAgents"
LOGS = Path.home() / "Library" / "Logs" / "factor-rotation"
LABEL = "com.factor-rotation.{}"

# job -> times on NYSE weekdays, New York time. The data jobs, the three passes (passes.py: headless, so the judge
# is always Fable 5.2 at high effort whatever the Claude app is set to), the close job for stops and time limits
# (primary 19 min before close and backup 14 min before close, both well before the 10-min MOC cutoff), the sync,
# continuous trading-week keep-awake (daytime + overnight), and the side facts about an hour and a half after each pass starts.
SCHEDULE = {
    "bars": ["16:30"],
    "nightly": ["19:00"],
    # Primary at close - 19m (9 min before MOC cutoff) + idempotent backup at close - 14m (4 min before cutoff).
    # run.sh gates on `fr trading-day --closing`, so half days (1:00 PM ET) run at 12:41/12:46 and full days at 15:41/15:46.
    "paper-close": ["12:41", "12:46", "15:41", "15:46"],
    # Half days sync at 13:20 ET (run.sh gates on --half); full days sync at 16:20 ET.
    "paper-sync": ["13:20", "16:20"],
    "side-facts": ["22:15", "23:45", "11:15", "14:15"],
    # Daytime (09:20 -> 16:45 ET) + overnight Sun-Thu (16:40/19:55 -> 09:30 ET next day) + Fri evening (-> 20:00 ET).
    "keep-awake": ["09:20", "16:40"],
    # 10 min before each pass (7:20 PM, 8:35 AM, 11:50 AM CT), mid-morning (10:15 AM CT), and 9 min before paper-close (12:32 / 15:32 ET).
    "gateway-preflight": ["09:35", "11:15", "12:32", "12:50", "15:32", "20:20"],
    # 7:30 PM, 8:45 AM and 12:00 PM Central.
    "pass-night": ["20:30"],
    "pass-morning": ["09:45"],
    "pass-midday": ["13:00"],
}
# Optional small-cap profile schedule (opt-in via `python3 deploy/launchd/install.py --smallcap`).
# Regular hours only (skips noisy small-cap overnight venues), staggered after the main swing book jobs.
SMALLCAP_SCHEDULE = {
    "smallcap-morning": ["09:55"],  # 8:55 AM CT (25m after open)
    "smallcap-midday": ["13:15"],   # 12:15 PM CT
    "smallcap-bars": ["16:40"],     # 3:40 PM CT (after swing bars)
    "smallcap-nightly": ["19:20"],  # 6:20 PM CT (after swing nightly)
}
# The organisation (org.py, docs/organization.md), opt-in via `python3 deploy/launchd/install.py --org`. One job;
# `fr org tick` decides which department runbooks are due at each time (org.RUNBOOKS; tests keep the two in step).
ORG_SCHEDULE = {
    "org": ["08:45", "16:40", "16:45", "17:00", "17:15", "17:30", "19:45", "20:15", "21:00", "21:45", "22:30", "23:30"],
}
# job -> New York times on Sundays as well: the night pass for Monday's session
SUNDAY = {"keep-awake": ["19:55"], "side-facts": ["22:15", "23:45"], "gateway-preflight": ["20:20"], "pass-night": ["20:30"]}
# job -> seconds between runs, every day. The clock (clock.py) starts the timed jobs above. The order job looks for a newly recorded pass each minute; a run with
# nothing to do reads two small files and ends. The watchdog (watch.py) checks every five minutes for anything broken.
# The public site (publish.py) is refreshed every 15 minutes; GitHub allows about ten site builds an hour.
EVERY = {"clock": 30, "paper-enter": 60, "watch": 300, "publish": 900}


def plist(job: str, path_env: str, every=None) -> dict:
    """A job's launchd agent: started every `every` seconds, or with no trigger of its own (the clock starts it)."""
    return {
        "Label": LABEL.format(job),
        "ProgramArguments": ["/bin/bash", str(REPO / "deploy" / "run.sh"), job],
        "WorkingDirectory": str(REPO),
        "EnvironmentVariables": {"PATH": path_env},
        **({"StartInterval": every} if every else {}),
        "StandardOutPath": str(LOGS / f"{job}.log"),
        "StandardErrorPath": str(LOGS / f"{job}.log"),
    }


def main() -> None:
    all_schedules = {**SCHEDULE, **SMALLCAP_SCHEDULE, **ORG_SCHEDULE}
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--smallcap", action="store_true",
                   help="install/uninstall the opt-in small-cap profile jobs (smallcap-morning/midday/bars/nightly)")
    p.add_argument("--org", action="store_true", help="install/uninstall the opt-in organisation job (org)")
    p.add_argument("jobs", nargs="*", choices=[[], *all_schedules, *EVERY], help="only these jobs (default: all)")
    a = p.parse_args()
    if (a.smallcap or a.org) and not a.jobs:
        every = {}
        schedule = {**(SMALLCAP_SCHEDULE if a.smallcap else {}), **(ORG_SCHEDULE if a.org else {})}
    else:
        every = {job: n for job, n in EVERY.items() if not a.jobs or job in a.jobs}
        base_sched = all_schedules if a.jobs else SCHEDULE
        schedule = {job: times for job, times in base_sched.items() if not a.jobs or job in a.jobs}
    if schedule and not a.uninstall:
        every = {"clock": EVERY["clock"], **every}   # a timed job never starts without the clock
    domain = f"gui/{os.getuid()}"
    if a.uninstall:
        for job in [*schedule, *every]:
            path = AGENTS / f"{LABEL.format(job)}.plist"
            subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True)
            path.unlink(missing_ok=True)
            print(f"removed {path.name}")
        return

    uv = shutil.which("uv")
    if not uv:
        sys.exit("uv is not on PATH; install it first")
    path_env = ":".join(dict.fromkeys([str(Path(uv).parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                                       "/usr/sbin", "/sbin"]))
    LOGS.mkdir(parents=True, exist_ok=True)
    print("jobs scheduled in New York time, whatever time zone this Mac is set to")
    for job, times in schedule.items():
        doc = plist(job, path_env)
        path = AGENTS / f"{doc['Label']}.plist"
        when = ", ".join(times) + " New York, Mon-Fri" + (f"; {', '.join(SUNDAY[job])} Sunday" if job in SUNDAY else "")
        if a.dry_run:
            print(f"\n{path}  ({when}; started by the clock job)\n{plistlib.dumps(doc).decode()}")
            continue
        AGENTS.mkdir(parents=True, exist_ok=True)
        subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True)
        path.write_bytes(plistlib.dumps(doc))
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
        print(f"installed {doc['Label']}: {when}")
    for job, seconds in every.items():
        doc = plist(job, path_env, seconds)
        path = AGENTS / f"{doc['Label']}.plist"
        if a.dry_run:
            print(f"\n{path}  (every {seconds} seconds)\n{plistlib.dumps(doc).decode()}")
            continue
        AGENTS.mkdir(parents=True, exist_ok=True)
        subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True)
        path.write_bytes(plistlib.dumps(doc))
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
        print(f"installed {doc['Label']}: every {seconds} seconds")


if __name__ == "__main__":
    main()
