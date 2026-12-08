# Verdict on a finalist

The Lab has nominated one experiment. The nomination and the promotion gate, as code reads it, are below.

Work down the gate. Do only the next step that is open, then stop and report; the rest waits for the calendar.

1. **Before the vault.** Score the finalist in the sandbox (`uv run fr replay score <name>`). Was the result predicted in the nomination's hypothesis? How many experiments were tried? If the sandbox result is already unconvincing against that many tries, record `not-shown` now and do not spend the vault on it:
   `uv run fr org verdict <name> not-shown --note "<why>"`
2. **The vault look,** once the gate shows the vault full: `uv run fr org vault <name>`. It runs the finalist and the baseline on the untouched passes and records the result. You get one. Read it as it is.
3. **The shadow run,** on later days: `uv run fr org shadow <name>` replays both on every pass recorded since the look, then score it with the command it prints. It needs five sessions.
4. **The verdict,** when the gate is open or the answer is already no:
   `uv run fr org verdict <name> real|not-shown --note "<the numbers and the reasoning, two or three sentences>"`
   `real` is refused unless every gate condition holds. It asks Engineering to prepare the promotion; the owner approves it.

If the gate is only waiting (not enough vault passes, shadow sessions or live record), say what it is waiting for and when you expect it, and finish.
