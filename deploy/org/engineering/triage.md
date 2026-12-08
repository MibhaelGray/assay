# Daily triage

Code ran `fr ops check` and read your inbox; both are below. If you are reading this, at least one of them has something in it.

For each finding, read the log or file it names, read-only, and put it in one of three classes:

- **External or already handled** (a brief network or Yahoo fault, IBKR's phone-login error 10197, an old log line a newer commit already fixed): one line in your report. No pull request.
- **Outside your authority** (the fix belongs in an owner-only path): do not edit. Describe the fault and the exact fix in Asks.
- **A reproducible fault you can fix:** first check the open pull requests in the facts so you don't duplicate one. Find the root cause. For a dead ticker, confirm by web search that it was delisted, acquired or renamed, not a one-day data gap. Then make the change the one way your mandate describes.

Then your inbox, top to bottom, the same way. Tick an item (`- [x]`) when its pull request is open, and say so in your report.

Stop after one pull request. Name what you left for tomorrow.
