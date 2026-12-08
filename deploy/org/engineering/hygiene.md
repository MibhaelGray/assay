# Weekly hygiene

Friday evening. A week of `fr ops check` with the unit tests, the week's commits outside the journal, and the open pull requests are below.

Look at three things, in this order, and stop when you have two pull requests:

1. **Universe and data.** A stale or missing ticker the Data department confirmed dead: remove it from the universe list it is in (say in the pull request that it changes a universe list).
2. **The week's commits.** Read the diffs of the non-journal commits for real faults: an unhandled failure, a leak, dead code left behind, a doc that now says something false. `README.md` and `docs/` going out of step with the code counts. Only open a pull request for something you can show.
3. **Friction in the passes.** Repeated refused commands or near-timeouts in `data/pass-logs/`. A fix there is almost always outside your authority: write the exact recommendation in Asks for the owner's next version.

No cosmetic changes. If the week is clean, say so in two lines and stop: a quiet week is a good result.

Pull requests you open tonight are judged by the merge rule on the next trading day, after that day's last pass.
