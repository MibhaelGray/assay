"""`fr publish`: put a fresh copy of the dashboard on the public GitHub site.

The owner asked on 2026-11-18 for a public site whose Refresh button shows fresh data. A GitHub site has no server,
so the page can't pull anything: this Mac does the pull instead. The `publish` job runs `fr publish --pull` every
15 minutes, which does what the local Refresh button does (today's prices, the paper account's fills and value) and
pushes the page as index.html to the repo's gh-pages branch, which GitHub Pages serves. The page's Refresh button
then loads the newest copy. A page that hasn't changed isn't pushed. The branch holds only that page; main and the
working tree are not touched. The site is public.
"""

import hashlib
import json
import logging
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from . import localdash, storage
from .config import CT

log = logging.getLogger(__name__)

BRANCH = "gh-pages"
STATE = Path("data/publish.json")
_NETWORK_ERRORS = (
    "could not resolve host",
    "could not resolve hostname",
    "failed to connect",
    "could not connect to server",
    "network is unreachable",
    "no route to host",
    "connection timed out",
    "operation timed out",
    "temporary failure in name resolution",
    "nodename nor servname provided",
    "connection reset by peer",
    "empty reply from server",
)


def _is_network_error(output: str) -> bool:
    low = (output or "").lower()
    return any(s in low for s in _NETWORK_ERRORS)


def _sanitize_error(output: str, returncode: int) -> str:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    summary = lines[-1] if lines else f"exit {returncode}"
    return re.sub(r"://[^@\s]+@", "://***@", summary)


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def site_url(remote: str) -> str:
    """https://github.com/Owner/repo.git or git@github.com:Owner/repo.git -> https://owner.github.io/repo/"""
    path = remote.removesuffix(".git").replace("git@github.com:", "").replace("https://github.com/", "")
    owner, repo = path.split("/")[-2:]
    return f"https://{owner.lower()}.github.io/{repo}/"


def stamp(html: str, now: datetime) -> str:
    """Mark the page with when it was published; the page shows it beside Refresh."""
    return html.replace("</head>", f'<meta name="fr-published" content="{now:%b %-d, %-I:%M %p} CT">\n</head>', 1)


def _last() -> str:
    try:
        return json.loads(STATE.read_text()).get("hash", "")
    except (OSError, ValueError):
        return ""


def run(root: Path = Path("."), pull: bool = False, force: bool = False) -> dict:
    remote = _git("remote", "get-url", "origin", cwd=root)
    now = datetime.now(CT)
    notes = {}
    if pull:
        # The local Refresh button's pull (serve.refresh) without its background threads: this process ends as
        # soon as the page is pushed, and a thread still writing bars then dies mid-pull.
        from . import bars, serve
        paper = serve._sync_paper()
        notes = {**bars.collect_quotes(serve._symbols()), "paper": paper}
    with tempfile.TemporaryDirectory() as d:
        site = Path(d)
        info = localdash.build(site / "index.html")
        html = (site / "index.html").read_text()
        digest = hashlib.sha256(html.encode()).hexdigest()
        out = {"url": site_url(remote), "market": info["market"], "at": f"{now:%-I:%M %p} CT", "pushed": False,
               "paper": notes.get("paper"), "failed": len(notes.get("failed") or [])}
        if digest == _last() and not force:
            return out
        (site / "index.html").write_text(stamp(html, now))
        (site / ".nojekyll").write_text("")
        _git("init", "-q", "-b", BRANCH, cwd=site)
        _git("config", "user.name", _git("config", "user.name", cwd=root), cwd=site)
        _git("config", "user.email", _git("log", "-1", "--format=%ae", cwd=root), cwd=site)
        _git("add", "-A", cwd=site)
        _git("commit", "-q", "-m", f"Dashboard published {now:%Y-%m-%d %-I:%M %p} CT", cwd=site)
        try:
            _git("push", "-q", "-f", remote, BRANCH, cwd=site)
        except subprocess.CalledProcessError as e:
            output = e.stderr or e.stdout or ""
            summary = _sanitize_error(output, e.returncode)
            if _is_network_error(output):
                log.warning("publish_push_offline error=%s", summary)
                return {**out, "offline": True}
            log.error("publish_push_failed error=%s", summary)
            raise
    storage.atomic_write_text(STATE, json.dumps({"hash": digest, "at": now.isoformat(timespec="seconds")}))
    return {**out, "pushed": True}
