# Weekly evaluation

Friday evening, after the close. The owner's scorecard, the lab's state, the vault ledger, each recent pass's version and fingerprint, and the week's refused commands are below.

Write a report the owner can read in three minutes, in this order:

1. **The fixed tests.** State each of PROJECT.md's tests (main, second, early) as the scorecard has it: the number, the sample behind it, and one of "shows signal", "shows none yet", "too early to say". Do not round a weak result up.
2. **By version.** How many sessions each live version has. Say which versions have too short a record to compare with the one before, and that this is a fact about the record, not about the version.
3. **The lab.** How many experiments since the last promotion, what the champion's margin is, and how much of that margin you would expect from that many tries on this many passes. A rough, stated estimate beats none.
4. **The vault.** How many settled passes it holds, and whether any of them have already been used to choose a version. If they have, they are not a holdout for that lineage: move the line with `uv run fr org sandbox-until <date> --reason "<why>"`, and say you did.
5. **Integrity.** Any fingerprint id that changed without a new version label; any refused command that suggests a pass reached for something it should not read; anything in the merge rule's week that touched scoring.
6. **One recommendation**, if you have one, about what to measure, not about how to trade.

If something here is the owner's call, add an ask to the chief of staff's inbox (`data/org/inbox/chief.md`).
