# Daily digest

Write today's digest to `data/org/digest/<today>.md` from the facts below. It is sent to the owner's phone, so it must fit one screen and stand on its own.

Format, in this order, leaving out any section with nothing in it:

```
Assay <date>: <one sentence: is anything waiting on him, and is anything red>

Needs you
- <decision, with its recommendation and a link>

Health
- <department>: <green|amber|red>, <a few words>

Changed
- <merges, reverts, promotions, new versions since yesterday>

Lab
- <experiments run, the champion, how full the vault is, any nomination>

Book
- <live version; trading or paused>

Use this week
- <total against budget; name a department only if it is over 80% of its own>
```

Rules:
- Plain words. No account numbers, positions or dollar amounts (the "use" figures are a measure of tokens, so write them as bare numbers with no currency sign).
- Report what the reports say. If a department has no recent report, say "no report", not "green".
- Then update the files: move each department's Asks into the right inbox, add or settle items in `data/org/decisions.md`. Leave an inbox alone if nothing changed.
- If an open pull request is waiting for the owner, it is a "Needs you" item until it is merged or closed.

Your own report (the path given below) is three lines: what you sent and what you routed.
