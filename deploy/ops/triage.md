# Assay Daily Ops Triage Runbook

Run an unattended, read-first daily health check and plumbing triage for Assay.

## Hard rules (never violate)
1. **Never edit files in `/Users/michael/Projects/Assay`.** Live `launchd` jobs run out of this checkout every minute (`paper-enter`, `watch`, `publish`, `nightly`). All code edits MUST happen in a temporary git worktree under `/tmp/assay-ops-*` branched off `origin/main`, and the worktree MUST be removed before you finish.
2. **Never push directly to `main`, never merge PRs, and never send paper/live orders** (`fr paper enter`, `close`, `sync`, `propose`).
3. **Never touch protected paths** (enforced by `uv run fr ops guard --base origin/main`):
   - `.claude/skills/swing-pass/`, `deploy/passes/`, `src/factor_rotation/paper/rules.py`, `proposals.py`, `versions.py`, `broker.py`
   - `PROJECT.md`, `journal/`, `.env*`
4. **Stay quiet when green.** If `fr ops check` is clean or only shows transient/external issues, open NO PR and send NO phone notification.
5. **Scope cap:** At most **1 PR** per daily run, max **250 lines** changed, strictly plumbing/bug-fix scope.
6. **Privacy in notifications:** Never include account numbers, positions, or dollar amounts in `fr ops notify`.

## Step-by-step
1. Run `uv run fr ops check --json` from `/Users/michael/Projects/Assay` (exit code `1` simply means findings exist).
2. If `"ok": true`, reply concisely (`All clean — no action needed.`) and stop.
3. For each finding, inspect the referenced log tail or file **read-only** to classify it:
   - **External / transient** (e.g., IBKR `10197` phone login, brief Yahoo/network hiccup, or an old pass log already addressed by a newer commit on `main`): record a brief diagnosis in your final summary; do not open a PR.
   - **Protected-boundary issue** (would require editing `SKILL.md`, `deploy/passes/`, `rules.py`, or `broker.py`): do NOT edit; summarize the issue and recommended fix in your final reply and send a 1-line `uv run fr ops notify` if it's an active error.
   - **Reproducible plumbing bug or confirmed dead/delisted universe ticker**:
     a. Check open PRs (`pull_request_list` with `state="open"`). If an open PR already covers this issue, do not open a duplicate; note it and stop.
     b. Verify root cause (for a stale ticker, confirm via web search or Yahoo that it was actually acquired/delisted rather than a temporary Yahoo glitch).
     c. Create a temporary isolated worktree off `origin/main`:
        ```bash
        git fetch origin main --quiet
        WT="/tmp/assay-ops-triage-$(date +%Y%m%d-%H%M%S)"
        BRANCH="ops/triage-$(date +%Y%m%d)-<short-slug>"
        git worktree add -b "$BRANCH" "$WT" origin/main
        ```
     d. Make the smallest clean fix + regression test inside `"$WT"`.
     e. Verify inside `"$WT"`:
        - `uv run python -m unittest discover -s tests` (must pass)
        - `uv run fr ops guard --base origin/main` (must exit 0)
     f. Commit with a clear message, push `"$BRANCH"` to `origin`, and open a PR against `main`:
        ```bash
        gh pr create --base main --head "$BRANCH" --title "Ops: <concise summary>" --body "<root cause, log snippet, guard output, test result>"
        ```
     g. Call `link_pull_request` with the returned PR URL so T3 Code tracks it on this thread.
     h. Send a concise 1-line notification:
        `uv run fr ops notify "Assay ops PR" "<concise summary> <pr-url>"`
     i. Always clean up the worktree:
        `git worktree remove --force "$WT"`
4. End with a short summary of findings, classification, and any PR URL opened.
