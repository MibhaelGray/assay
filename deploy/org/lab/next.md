# Nightly follow-up

A weeknight, before the cycle runs. You are here because the queue is running low and the week still has room. The facts below say how many hypotheses you may queue tonight; it is one or two.

1. **Read what the last cycle did.** For anything that finished, `uv run fr replay lab errors <name>` shows its worst takes and biggest misses. A canary that failed tells you something too: say what.
2. **Decide the next question.** The best follow-up is the one last night's result makes most worth asking, not a variation on whatever scored highest. If a result surprised you, the surprise is the hypothesis. If nothing has run yet, start from the champion's errors.
3. **Pick the sample that answers it** (your mandate). If a backtest or a feature study answers it, run that now and queue nothing: it costs no judge tokens and has a far larger sample.
4. **Queue it**, one change per experiment, with the expectation written first:

   `uv run fr replay lab add <name> --variant <rubric> [--prompt-file data/replays/prompts/<file>.md] [flags] --hypothesis "<expectation, size, reason>"`

Do not nominate: that is Friday's decision, made with the whole week in view. Queueing nothing is a fine result if nothing is worth a try.

Your report: what you read, what you queued and why, in a few lines.
