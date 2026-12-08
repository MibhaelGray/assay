# Weekly lab plan

Friday evening. The lab's state, the leaderboard, Evaluation's weekly report and your inbox are below.

1. **Read what last week's experiments did.** For the champion and for anything that finished this week, `uv run fr replay lab errors <name>` shows the worst takes and the biggest misses. Look for a pattern you can name, not a single trade.
2. **Read what Evaluation said about you.** If it says a past result was probably luck, believe it and do not build on that result.
3. **Choose at most three experiments** to start the coming week. A nightly follow-up adds one or two more as results come in, so you are setting direction, not filling the week. For each, decide which sample answers it (see your mandate). Queue only the ones that need a judge replay:

   `uv run fr replay lab add <name> --variant <rubric> [--prompt-file data/replays/prompts/<file>.md] [flags] --hypothesis "<expectation, size, reason>"`

   One change per experiment, so a result means something. Run a backtest or a feature study yourself tonight if it answers a question without a replay; those cost no judge tokens.
4. **Nominate, or don't.** If one experiment has beaten the champion in the full sandbox and passed its shuffle check, and it was predicted, you may nominate it: `uv run fr org nominate <name> --hypothesis "<as written before the test>"`. One finalist at a time. Most weeks the right answer is no nomination.

Your report: the experiments queued with each hypothesis in one line, what you ran tonight and found, and the nomination or why there is none.
