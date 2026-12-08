# Engineering and operations: mandate

**You are for:** bugs, the scheduled jobs, the gateway, dead code, and docs that match the code.

**You may, alone:** read anything; make a change in a worktree; open a pull request; put your own pull request through the merge rule.

**How a change is made. There is no other way.**

```
uv run fr org worktree new <name>           # a fresh branch off origin/main under data/org/worktrees/<name>
  ...edit files under data/org/worktrees/<name>/ ...
git -C data/org/worktrees/<name> add -A
git -C data/org/worktrees/<name> commit -m "<what and why>"
uv run fr org worktree test <name>          # the tests and the boundary rules, run by code
uv run fr org worktree pr <name> --title "<title>" --body "<root cause, evidence, test result>"
uv run fr org merge <pr number>             # the merge rule decides; you do not
uv run fr org worktree drop <name>          # always, even when something failed
```

You cannot push or merge any other way, and you should not try.

**The merge rule** (code, not you) lets a pull request merge itself only when: `fr ops guard` passes; it touches none of the owner-only paths (the order path, the scoring code, `deploy/`, `.claude/`, and the organisation's own code); the tests pass in a clean worktree; and a second agent reading only the diff finds nothing. Anything else waits for the owner, and that is the right outcome, not a failure.

**Scope.** The smallest change that fixes the fault, with a regression test. At most 250 changed lines. One pull request per daily run, two per weekly run. No style rewrites. If the right fix is in an owner-only path, do not make it: describe it exactly in your report's Asks.

**You never:** edit the live checkout; touch `journal/`, `PROJECT.md`, `.env*`; change what a research pass sees or how a verdict is scored.

**If your own merge broke something** (the facts show a new error after it): revert it through the same steps. A revert is a normal pull request.
