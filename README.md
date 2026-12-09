# Assay

An autonomous, AI-discretionary swing trading system (1–10 trading sessions, S&P 500 benchmark) running on an IBKR paper account.

Code ingests market data, primary filings, and alt data to screen ~1,920 US-listed stocks and ETFs for unusual events; LLM research and a calibrated judge apply discretion to decide what to trade; deterministic execution code sizes, hedges, and routes orders. Every screen, research dossier, and verdict—taken or passed—is frozen point-in-time so the system can continuously test new data feeds, judge architectures, and models without waiting months for live feedback.

What the project is for, and the rules it is built by: [PROJECT.md](PROJECT.md). Read that first.

## What we're building toward

Pure quant struggles to read nuance in an 8-K or weigh a filing against live tape; pure human discretion is slow, inconsistent, and hard to test systematically. Assay sits between the two, organized around four pillars:

1. **Granular, point-in-time data feeds.** Continuously layer in richer primary and microstructure inputs—SEC EDGAR filings, daily and 5-minute intraday bars, live quotes, borrow/positioning side data, X/alt feeds, and next-stage feeds like structured Form 4/8-K extraction, intraday VWAP/closing flow, and options structure—freezing every feed point-in-time from day one so it compounds into replayable history.
2. **Calibrated model discretion.** Use LLMs for what only LLMs do well: synthesizing filings, technical setups, positioning, and market regime into ranked, hedged swing setups with explicit falsifiers—while keeping context lean and high-signal.
3. **High-velocity, leak-free testing.** Compress iteration from weeks to minutes via hermetic offline judge replay (`fr replay`), quantitative feature-IC screening, paired A/B testing, and untouched rolling holdout vaults.
4. **Progressive autonomy & a compounding corpus.** Automate ingestion, research, execution, shadow evaluation, and structured experiment tracking—building a permanent corpus of point-in-time inputs and 5m-bar realized outcomes that can eventually support learned meta-calibrators and fine-tuned specialist judges.

## Architecture

```
  Yahoo daily + 5m bars ────┐
  Live IBKR quotes + borrow ┤
  SEC EDGAR filings/packets ┤
  X / side data (archived) ─┘
                            ▼
  1. SCREEN   fr screen --live      v8 two-channel shortlist (up to 25, sector-diverse, dynamically sized):
                                    Channel A (earnings + rare SEC filings), Channel B (Tape Surprise Energy),
                                    Stage-0 Headline Bouncer (Sonnet 5.5 low), submodular ERV selection
                            ▼
  2. RESEARCH one Sonnet agent per name (web + primary filings), checked by fr paper depth;
              all screens and agent reports frozen point-in-time in journal/
                            ▼
  3. JUDGE    fr paper judge (v9 jury): 3 parallel Sonnet 5.5 medium ballots across forward/shuffled/reverse
              candidate orders, meridian_v9 rubric + PIT Meridian data + 5m micro + 5y regime + lean reports, taking on 3/3
              unanimous consensus; Fable 5.2 orchestrates open-trade reviews & recording (no scorecards/lessons)
                            │  fr paper propose writes journal/paper/proposals/<day>.json
                            ▼
  4. TRADE    order job (fr paper enter, every minute): risk-based sizing, gateway bid/ask &
              spread guards, routes to IBKR paper; stops every 10 min, time limits at close
                            ▼
  5. SCORE    fr paper learn (owner only): takes vs passes by conviction, rank, door/route,
              hedged vs outright; 5m-bar stop replay; post-mortems on every closed trade
                            ▼
  6. REPLAY   fr replay (offline research lab): hermetic zero-tool paired A/B backtesting on
              frozen dossiers, cutoff-gated, scored against exact 5m-bar outcomes, logged in
              data/replays/registry.{json,csv} & LEADERBOARD.md
```

- **Code and AI have separate jobs.** Passes research, decide, and write files. They cannot send orders: only `paper/broker.py` does, and only to a paper account.
- **Everything is frozen point-in-time in `journal/`** and committed to git: screens, research reports, proposals, marks, fills, and post-mortems. Live scoring, the dashboard, and offline replay all read from the same immutable record.
- **Verdicts are public before their outcomes.** Each pass is committed and pushed as it finishes (`timestamp.py`, since 2026-11-30), so git history timestamps every verdict within ~1 minute of recording.
- **The live judge stays uninfluenced.** Live passes never read past scorecards, lessons, or unpromoted side feeds, so every version builds a clean out-of-sample track record.

## Offline Replay & Experiment Lab (`fr replay`)

Because every live pass archives its exact pre-outcome screen (`journal/screens/live/`), research reports (`journal/research/agents/`), optional pre-open positioning (`journal/paper/side/`), and pass-time marks (`journal/paper/entries/`), `fr replay` lets us A/B-test new judge prompts, context budgets, data injections, and models in minutes instead of weeks:

- **Hermetic, leak-free execution:** runs Claude Code with `--tools ""`, `--strict-mcp-config`, `--setting-sources ""`, `--disable-slash-commands`, `--no-session-persistence`, `--max-turns 1`, a runtime `num_turns == 1` check, and an empty `/tmp` working directory—zero web, file, or MCP access.
- **Knowledge-cutoff enforcement:** `MODEL_CUTOFFS` and `--since` block any model from replaying passes on or before its pretraining cutoff.
- **Fast & cheap by default:** defaults to `claude-sonnet-5-5` (`medium`) so live Fable quota is untouched, with `--fast` compact pass output, single-report dossier deduplication, parallel workers, prompt-cache-friendly sweeps (`fr replay sweep`), and a persistent 5m-bar outcome cache (`~0.05s` scoring).
- **Structured registry:** `fr replay board` compiles every experiment's config, hypothesis, `prompt_sha`, train/holdout split, conviction curve (`c1..c5`), and paired A/B deltas into `data/replays/registry.json`, `data/replays/registry.csv`, `data/replays/LEADERBOARD.md`, and per-experiment `scorecard.json`.
- **Promotion discipline:** changes move through dev replay (`<=` train cutoff) + `--shuffle` stability → one-shot untouched holdout vault → target-model check → live shadow run → versioned cutover (`versions.py`).

## How it runs

Everything runs on one Mac through launchd (times Central, trading days):

| When | Job | What it does |
|---|---|---|
| 3:30 PM | `fr bars` | daily bars from Yahoo |
| 6:00 PM | nightly | brief, earnings dates, and screen; commits and pushes the rest of `journal/` |
| 7:30 PM (Sun–Thu) | night pass | judges the after-hours screen for the next session |
| 8:45 AM | morning pass | judges pre-market and opening tape |
| 12:00 PM | midday pass | judges morning tape and reviews open trades |
| every minute | `fr paper enter` | sends a recorded pass's takes and exits to the paper account |
| every 10 min, 8:40 AM–2:40 PM | `fr paper enter` | stops: a trade past its stop exits at once, hitting the bid or ask |
| 2:45 PM | `fr paper close` | time limits, and any stop exit not sent during the day, into the closing auction |
| 3:20 PM | `fr paper sync` | fills, positions, and account value |
| every 5 minutes | `fr watch` | phone alert (ntfy and Telegram) on job failures, missed passes, quote refusals, or gateway downtime |
| every 15 minutes | `fr publish --pull` | refreshes the public copy of the dashboard |

Each live pass runs Claude Code headless (`fr pass <name>`). Fable 5.2 at high effort orchestrates the pass (open-trade reviews, post-mortems, recording), research agents run on Sonnet 5.5 at medium effort (one per candidate), and screen judging runs via `fr paper judge` (v9 jury, `meridian_v9` rubric + PIT Meridian data: 3 parallel Sonnet 5.5 medium ballots).

## The swing book

One paper book of $1,000,000 on an IBKR paper account, live since the night of 2026-11-15:

- A pass judges up to 25 candidates (dynamically sized by v8 ERV + submodular sector/hedge diversity) and takes every idea passing 3/3 unanimous jury consensus (conviction 3+, each with its own stop `1%` up to ATR-scaled `8–15%` and time limit `1–10` sessions).
- Each trade is sized inversely to its stop width so planned risk stays fixed: ~0.15% of the book if stopped at conviction 3, scaling up to 2x at conviction 5 (typical leg ~3% of the book, capped at 6%). Rules live in `.claude/skills/swing-pass/` and `paper/rules.py`.
- A trade's hardest-to-fill leg is ordered first; its hedge leg only follows filled shares, so a stuck leg never leaves an unhedged position.
- Every order requires live paper-gateway bid/ask quotes. Overnight and regular-hours entries only cross inside a 0.5% spread (2% in extended hours and on exits), cancelling unfilled remainders immediately. Wide or illiquid night takes queue for 8:35 AM CT regular hours; regular-hours entries try midpoint for 10 seconds before crossing and stand down if the spread stays wide or the name already moved >1 ATR in our direction.
- A 10% drawdown from peak pauses new entries automatically (`drawdown.py`) until resumed with `fr paper resume --book swing`. `fr paper halt` pauses entries manually.

## Small-Cap Profile (`--profile smallcap`)

A dedicated, fully isolated small-cap version of Assay lives in the same repo via `FR_PROFILE=smallcap` / `fr --profile smallcap` (`profiles.py`, `smallcap.py`):

- **Universe (`fr smallcap --write`):** US-listed operating common stocks worth **$250M–$2.5B** (`$175M–$3.25B` hysteresis), median 60d dollar volume **>= $5M/day** (`$3.5M` to stay), price `>= $5`, and `>= 200` sessions of history. Strips CEFs, BDCs, REITs, SPACs, trusts, warrants, units, and preferreds, and tags clinical biotech/pharma names (`biotech: true`).
- **Tuned screening & benchmark:** Reuses the `v8` two-channel screen + v9 jury (`meridian_v9`) 3-ballot judge with `IWM` (Russell 2000) as benchmark and fallback hedge (sector/industry ETF used when `corr_60d >= 0.50`), `min_atr_pct = 1.5%`, `max_candidates = 20`, lower Form 4 insider thresholds (`$50k` single / `$25k` cluster), Channel A disclosure ERV boost (`+0.40`), and an explicit small-cap base-rate warning on heavy-volume no-filing up-spikes.
- **Regular hours & shadow-scored isolation:** Runs 2 regular-hours passes/day (`morning` 8:55 AM CT, `midday` 12:15 PM CT — skips noisy small-cap overnight venues) into completely separate storage (`journal_smallcap/`, `data/smallcap/`). Shadow-scored by default (`live_orders = False`): automatically archives live pass-time marks, real IBKR bid/ask spreads, and IBKR borrow/short facts without touching the main IBKR paper account.

```bash
uv run fr smallcap --write                   # rebuild smallcap_stocks.json & backfill 5y bars
uv run fr --profile smallcap screen          # settled daily small-cap shortlist
uv run fr --profile smallcap pass morning    # run headless small-cap morning pass
uv run fr --profile smallcap paper learn     # score small-cap verdicts vs IWM
python3 deploy/launchd/install.py --smallcap # opt-in launchd schedule (Mon-Fri)
```

## Meridian R2 Data Lake & Quant Lab (`fr lake`)

When `/Users/michael/.config/assay/r2.env` is configured, Assay integrates read-only, strictly point-in-time (`available_at <= as_of`, Sharadar `SF1` `ART`/`ARQ` `datekey <= as_of`) feeds from the `meridian-lake` R2 warehouse across both the main swing book and the small-cap book (`meridian.py`, `quant_lab.py`):

- **Primary & hygiene (live-safe):** Deterministic Sharadar `ACTIONS.parquet` cash-buyout/delisting guard + `8-K Item 3.02` / `424B5` / `S-3ASR` dilution & distress alerts in `screen_v8.py`, Sharadar `security_master` operating-company hygiene in `smallcap.py`, exact daily market caps (`fr caps --meridian`), FRED credit spreads & `VIX/VXV` vol term structure in `MARKET.md`, and point-in-time SEC 10-Q/10-K financials, cash runway, share dilution, and SMID `sleeve2` 10-Q extractions in candidate packets (`paper/packets.py`).
- **Compounding dataset & replay lab:** Multi-day IBKR borrow fee/lendable velocity, FINRA short interest, Nasdaq 4w EPS revision breadth, and small-cap SIP NBBO spreads feed `paper/side.py` and `fr features study`, plus opt-in `--meridian` cards in `fr replay` / `fr replay lab`.
- **Survivorship-free 1–5 session backtester (`fr lake study`):** Vectorized multi-year point-in-time backtesting on Sharadar `SEP`/`SFP`/`DAILY`/`SF1(ART)` + 8-K 2.02 BMO/AMC earnings calendar with calendar-date-clustered t-stats and Train/OOS splits for both Normal and Small-Cap cohorts.

```bash
uv run fr lake status                     # local Meridian cache status
uv run fr lake sync                       # sync hot PIT feeds (also runs nightly in deploy/run.sh)
uv run fr lake sync --backtest            # sync multi-year survivorship-free Sharadar warehouse
uv run fr lake inspect ZYME               # inspect PIT financials, dilution, 10-Q signals & positioning
uv run fr lake study                      # run survivorship-free 1-5d swing quant study (Swing + SmallCap)
uv run fr caps --meridian                 # refresh exact daily market caps from Sharadar DAILY
```

## Safety

- **Paper only.** `paper/broker.py` is the only code that sends orders. It refuses anything except a paper port and a paper (`DU`) account.
- **By-hand runs are dry runs.** Manual runs print what they would send unless given `--execute`. Set `FR_PAPER_SEND=0` to be sure.
- **Passes can't trade.** Live passes run with a fixed command allowlist and record verdicts only; the order job trades them. Replay runs with zero tools and never touches `journal/` or the broker.

## Auditing the record (`fr audit`)

One command audits the verdict table, the closed trades and the Meridian feeds from a cache: about a second, about a hundred lines. An agent asked to audit anything here starts with `uv run fr audit guide`, which is the whole method, and does not read the CSVs or write scripts.

```bash
uv run fr audit guide                     # how to audit, what each number means, how far to trust it
uv run fr audit                           # the standard report (add --refresh if a pass recorded since the daily rebuild)
uv run fr audit cut fcf --side short      # any grouping, with filters (--where, --takes, --version, --since, --sandbox)
uv run fr audit scan --side long          # every numeric column ranked by how steadily it sorts results
uv run fr audit lake --remote             # each Meridian feed's newest row, and when R2 last rewrote it
uv run fr audit replays v8_jury_fixed_ctrl v9_jury_fixed_primary   # two saved judge replays on shared passes
```

Results are scored from a price the book could trade (`te_bps`): a night verdict enters at the next regular open, and a verdict the book could not have entered is left out. Each stock verdict carries its point-in-time Meridian fundamentals (`m_*`). The cache lives in `data/audits/`, which research passes can neither read nor rebuild; a department's run sees sessions up to the lab's sandbox line only.

## Quick start

```bash
uv sync
uv run fr bars                # backfill five years of daily bars (no IBKR needed)
uv run fr serve               # dashboard at http://localhost:8765, with a Refresh button
uv run fr dashboard           # or a static copy built from the journal
uv run fr paper status        # the account against the book (read-only)
uv run fr paper learn         # owner's record: takes vs passes by conviction, rank, door/route, hedged vs outright
uv run fr paper desk          # what a pass reads: open trades, waiting entries, post-mortems due
uv run fr baskets check       # verify themed basket definitions
uv run fr replay list         # list frozen replayable passes, variants, and saved experiments
uv run fr replay run exp_1 --variant calibrated --fast   # offline Sonnet replay on settled passes
uv run fr replay score exp_1 --compare sonnet_v6 --split 2026-11-20
uv run fr replay board        # rebuild data/replays/registry.{json,csv} and LEADERBOARD.md
uv run python -m unittest discover -s tests
```

Setting up the Mac (paper gateway, launchd): [docs/operations.md](docs/operations.md#setup-macos).

## Dashboard

`fr serve` serves `dashboard/page.html`, with views for **Today**, **Portfolio**, **Swing research**, **Market**, **Baskets**, **Earnings**, and **Chart**. On the Baskets view the Refresh button becomes **Refresh baskets**: it pulls one bulk quote for the baskets' names and redraws the baskets in place in about half a second, where a full refresh rebuilds every panel and takes about ten seconds. The same dashboard publishes every 15 minutes to the [public site](https://mibhaelgray.github.io/assay/) (older archive on claude.ai: [Factor Rotation Ledger](https://claude.ai/artifact/TVknCZmSXjToEPbmMGPSKv)).

## Layout

| Path | Holds |
|---|---|
| `src/factor_rotation/` | the `fr` CLI, screens, data feeds (`bars`, `edgar`, `earnings`, `borrow`, `quotes`, `xfeed`), and live pass runner |
| `src/factor_rotation/paper/` | the swing book: proposals, order execution, broker guards, 5m-bar scoring (`learn`), and offline replay lab (`replay`) |
| `journal/` | immutable point-in-time record in git: briefs, screens, agent research reports, proposals, fills, side data, post-mortems |
| `data/` | local disk data (gitignored): daily/5m bars, pass logs, drafts, and `data/replays/` experiment registry & leaderboards |
| `dashboard/` | the dashboard page and its local wrapper |
| `deploy/` | launchd schedule (`launchd/install.py`), `run.sh`, IBKR paper gateway docker-compose, pass prompts |
| `.claude/skills/swing-pass/` | live research & judging skill |

## More detail

- [docs/operations.md](docs/operations.md): data sources, every job, headless passes, setup, and backup
- [docs/signals.md](docs/signals.md): forced flows, screen and universe, themed baskets, dashboard, and Portfolio view
- [docs/paper-trading.md](docs/paper-trading.md): order rules and guards, how the book learns, and paper gateway setup
- [docs/future-ideas.md](docs/future-ideas.md): ideas kept for later; nothing there is approved
