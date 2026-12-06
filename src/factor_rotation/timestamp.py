"""A pass's record goes to GitHub as the pass ends, so the public history shows each verdict before its outcome.

Until 2026-11-30 only the nightly job committed the journal (6:00 PM CT). A night pass that recorded at 8:00 PM CT
reached the public repo 22 hours later, after its trades had gone in and a whole session had traded on them; a
morning pass waited nine hours. The files said the verdicts came first, and nothing outside this Mac could confirm
it. Now `passes._run` calls `commit()` once a real pass has recorded: its verdicts, reviews, research and screen
are committed and pushed within a minute or so of recording, and GitHub's own record of the push is the outside
clock.

What it does not do, on purpose:

- It never pulls, rebases or stashes. The order job writes journal files every minute, and a stash would put an
  older copy of a tracked file in front of it for a moment. If the push is refused (the remote is ahead, or there
  is no network), the commit stays local and the nightly job's own pull and push carry it.
- It commits only the folders a pass writes (PATHS), whatever else is staged or edited in the checkout. The order
  job's files (entries, fills, spreads) and the side facts stay with the nightly job.
- It never fails a pass. Whatever goes wrong is returned and logged; the verdicts are already recorded and trading.

A shadow pass records on a copy of the journal and is never committed. `FR_PASS_COMMIT=0` turns this off.
"""

import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path

from . import journal, profiles
from .config import CT

log = logging.getLogger(__name__)

# What a pass leaves in the journal, relative to it: the verdicts and reviews, the research depth, post-mortems
# (the night pass), the research note with the agents' reports and the judge's transcript, and the live screen
# with every hit it saw.
PATHS = ("paper/proposals", "paper/pass_reviews", "paper/research", "paper/postmortems", "research",
         "screens/live", "screens/hits")
TIMEOUT = 60   # seconds for any one git call: a push with no network must not hold the pass's "recorded" alert


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT)


def _busy(top: Path) -> bool:
    """A rebase or merge is under way in the checkout: leave it alone."""
    for mark in ("rebase-merge", "rebase-apply", "MERGE_HEAD"):
        got = _git("rev-parse", "--git-path", mark, cwd=top)
        if got.returncode == 0 and (top / got.stdout.strip()).exists():
            return True
    return False


def commit(session, name: str, root: Path | None = None, push: bool = True) -> dict:
    """Commit what the `name` pass for `session` left in the journal and push it. Returns what happened:
    {"commit", "pushed", "at"} when there was something to commit, {"commit": None} when there was not,
    {"skipped": why} or {"error": why} otherwise. Never raises."""
    if os.environ.get("FR_PASS_COMMIT") == "0":
        return {"skipped": "FR_PASS_COMMIT=0"}
    root = (journal.JOURNAL if root is None else root).resolve()
    try:
        found = _git("rev-parse", "--show-toplevel", cwd=root)
        if found.returncode:
            return {"skipped": "the journal is not in a git checkout"}
        top = Path(found.stdout.strip())
        if _busy(top):
            return {"skipped": "a rebase or merge is in progress"}
        paths = [str(root / p) for p in PATHS if (root / p).exists()]
        if not paths:
            return {"commit": None}
        added = _git("add", "--", *paths, cwd=top)
        if added.returncode:
            return {"error": f"git add: {added.stderr.strip()[-200:]}"}
        if _git("diff", "--cached", "--quiet", "--", *paths, cwd=top).returncode == 0:
            return {"commit": None}
        now = datetime.now(CT)
        tag = "SmallCap Journal" if profiles.is_smallcap() else "Journal"
        made = _git("commit", "--quiet", "-m", f"{tag} {session}: {name} pass verdicts, committed as the pass ended",
                    "--", *paths, cwd=top)
        if made.returncode:
            return {"error": f"git commit: {(made.stderr or made.stdout).strip()[-200:]}"}
        out = {"commit": _git("rev-parse", "--short=10", "HEAD", cwd=top).stdout.strip(), "pushed": False,
               "at": now.isoformat(timespec="seconds")}
        if push:
            sent = _git("push", "--quiet", cwd=top)
            out["pushed"] = sent.returncode == 0
            if sent.returncode:
                out["push_error"] = sent.stderr.strip()[-200:]
                log.warning("pass record committed (%s) but not pushed; the nightly job will push it: %s",
                            out["commit"], out["push_error"])
        return out
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not commit the pass record: %s: %s", type(e).__name__, e)
        return {"error": f"{type(e).__name__}: {str(e)[:200]}"}
