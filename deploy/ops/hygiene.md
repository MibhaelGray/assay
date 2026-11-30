# Assay Weekly Hygiene & Audit Runbook

Run an unattended Friday post-close hygiene and reliability sweep for Assay.

## Hard rules (never violate)
1. **Never edit files in `/Users/michael/Projects/Assay`.** All edits MUST happen in a temporary git worktree under `/tmp/assay-ops-*` branched off `origin/main`, and every worktree MUST be removed before you finish.
2. **Never push directly to `main`, never merge PRs, and never send paper/live orders.**
3. **Never touch protected paths** (`uv run fr ops guard --base origin/main` must pass on every branch):
   - `.claude/skills/swing-pass/`, `deploy/passes/`, `src/factor_rotation/paper/rules.py`, `proposals.py`, `versions.py`, `broker.py`
   - `PROJECT.md`, `journal/`, `.env*`
4. **No cosmetic churn.** Only open a PR for verified ticker rot, clear bugs, missing regression tests on real error paths, or concrete dead code. Never rewrite working style or touch `screen.py` / `universe.py` unless fixing a proven bug.
5. **Scope cap:** At most **2 small PRs** per weekly run (e.g., one universe hygiene PR, one code/test hygiene PR), each <= **250 lines** changed.
6. **Privacy in notifications:** Never include account numbers, positions, or dollar amounts in `fr ops notify`.

## Step-by-step
1. Run read-only diagnostics from `/Users/michael/Projects/Assay`:
   - `uv run fr ops check --days 7 --tests --json`
   - `uv run fr baskets check --json`
   - `git log --since="7 days ago" --oneline -- . ':!journal'`
   - Check open PRs (`pull_request_list` with `state="open"`) so you never duplicate existing ops PRs.
2. Review three areas:
   - **A. Universe & data hygiene**:
     - For any `bars:stale` or `bars:missing` symbols reported by `fr ops check`, verify whether each ticker was delisted, acquired, or renamed (via web search / Yahoo). For confirmed dead tickers in `index_stocks.json`, `foreign_stocks.json`, or `smallmid_stocks.json`, prepare a clean removal PR (noting in the PR body that it modifies a universe list, not `versions.py` `SYSTEM`).
     - If `caps:stale` or `caps:missing` or weak baskets appear, note them in your weekly digest for the owner (do not auto-edit `baskets.json`).
   - **B. Pass-log & tool friction**:
     - Inspect the past 7 days of `data/pass-logs/*.json` for repeated refused commands, near-timeout passes, or recurring scraper/EDGAR failures.
     - If a fix belongs in `.claude/skills/swing-pass/` or `deploy/passes/`, do **not** edit it—write the exact recommendation in your digest for the owner's next version cut.
   - **C. 7-day code reliability audit**:
     - Review non-journal commits from the past 7 days for real bugs, unhandled failure modes, log/resource leaks, or dead code. Only open a PR if you find a clear, testable improvement.
3. For each actionable fix (max 2 PRs):
   a. Create a temporary isolated worktree off `origin/main`:
      ```bash
      git fetch origin main --quiet
      WT="/tmp/assay-ops-hygiene-$(date +%Y%m%d-%H%M%S)"
      BRANCH="ops/hygiene-$(date +%Y%m%d)-<short-slug>"
      git worktree add -b "$BRANCH" "$WT" origin/main
      ```
   b. Apply the minimal fix + regression test in `"$WT"`.
   c. Verify inside `"$WT"`:
      - `uv run python -m unittest discover -s tests` (must pass)
      - `uv run fr ops guard --base origin/main` (must exit 0)
   d. Commit, push `"$BRANCH"` to `origin`, open a PR with `gh pr create --base main --head "$BRANCH" --title "Hygiene: <concise summary>" --body "<evidence, guard output, test result>"`, and call `link_pull_request` with the PR URL.
   e. Always clean up the worktree: `git worktree remove --force "$WT"`.
4. If you opened at least one PR (or found an active error requiring the owner), send a single concise summary via `uv run fr ops notify "Assay weekly hygiene" "<summary + PR URL(s)>"`. If everything is clean, stay silent on phone notifications.
5. End with a crisp weekly digest: health status, PRs opened, and any recommendations held for the owner (such as `SKILL.md` / `v6` ideas or basket/caps notes).
