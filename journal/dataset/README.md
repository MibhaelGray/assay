# The verdict table

Rebuilt by `uv run fr paper dataset` (the nightly job). Last built 2026-12-08T19:04-05:00, 1144 verdicts. Don't edit these files: they are rebuilt from the journal's day files, which stay the record.

- `verdicts.csv`: one row per verdict, takes and passes alike. The verdict columns never change once recorded; the outcome columns fill in as plans and trades finish.
- `versions.csv`: the version ledger (src/factor_rotation/paper/versions.py) with counts.
- `columns.csv`: every column with its role and meaning, for scripts.
- `hits.csv` (2242 rows; columns in `hits_columns.csv`): every name that hit a setup on a pass's screen from 2026-11-29, on the judge's list or not, scored on the default trade and plan from the screen's live price. It answers what the list left out. Its replay is not a verdict's: the entry is the screen's price, the stop is checked at closes only, and nothing says a hit could have been entered (src/factor_rotation/paper/hits.py). Keep `run` = 1 to count a name that hits pass after pass once.

Every column has a role, which says when its value became known:

- **decision**: known when the verdict was recorded: what the screen showed, the judge decided and the research found. The only columns a model may learn from.
- **outcome**: known only afterwards: the replay, the fill, the real result, the post-mortem. What a model predicts, never an input.
- **key**: ids, dates and version stamps: for joining, splitting by time and comparing versions; evidence of neither.

To study or train on the table: inputs are the `decision` columns only, the target is one `outcome` column, and splits go by `session` (trades overlap in time, so a random split leaks).

Long text (the judge's structured reasoning, the research reports) stays in the journal, joined by `id`, `session` and `pass`: journal/paper/proposals/<session>.json and journal/research/agents/<session>-<pass>.json.

Replay results (`plan_bps` and the like) are before costs; the tests take 25 bp off. `paper_bps` is after commissions.

| column | role | meaning |
|---|---|---|
| `id` | key | verdict id, <session>-P<nn>; joins to the proposals file, book trades and research |
| `session` | key | the trading session the verdict is for |
| `pass` | key | night, morning or midday (late/late2: extra night passes run by hand) |
| `recorded_at` | key | when the pass recorded, New York time |
| `repeat_of` | key | id of the earlier verdict this one repeats: the last verdict on the same name within three sessions, with no SEC filing that verdict didn't see and under 1.5 ATR of movement since (the screen's re-judge rule as it stands, applied to every session). From v6 the tests count the earlier verdict and leave this one out; earlier versions ran looser rules and are scored as they were |
| `version` | key | system version: pre-v5 before session 2026-11-30, then v5 and on (versions.py) |
| `version_stamped` | key | True when the version was stamped at record time; False when it is read from the session date |
| `fingerprint` | key | id of the judge-and-research setup (skill, prompts, models, sizing); blank before v5 |
| `fp_screen` | key | hash of the screen code and universe |
| `judge_model` | key | model that judged the candidate (Sonnet 5.5 from v7; Fable 5.2 in v5-v6) |
| `judge_effort` | key | the candidate judge's effort |
| `agent_model` | key | model the research agents run on by default |
| `commit` | key | git commit the pass ran on (+edits when the code had uncommitted changes) |
| `name` | decision | ticker, basket or pair name |
| `kind` | decision | stock, etf, basket, factor or own (the judge's own idea) |
| `direction` | decision | long or short |
| `setup` | decision | the screen setup that put it on the list |
| `door` | decision | disclosure (something was published) or market_move (the price moved) |
| `route` | decision | earnings, edgar_filing, peer_readthrough, volume_shock, macro_etf_shock, chart_control or own |
| `door_recorded` | decision | True when the screen recorded door and route (from 2026-11-25); False when derived from the setup |
| `tier` | decision | universe tier: smallmid ($600M to $10B, $15M a day; originally $600M-$3B / $25M from 2026-11-29, expanded 2026-12-05), etf_basket (fund, basket or factor pair) or large_mid (the rest) |
| `tier_recorded` | decision | True when the tier was stamped as the verdict was recorded (from 2026-11-29); False when read from today's lists |
| `market_cap` | decision | the stock's market value in dollars on the last session before the verdict: the latest pull (about monthly, caps.py) scaled by the stock's price change since it was pulled; blank for funds, baskets, pairs and the judge's own ideas |
| `market_cap_recorded` | decision | True when the value was stamped as the verdict was recorded (from 2026-11-29); False when looked up afterwards (`fr caps --past`: also corrected for shares issued or bought back, where Yahoo keeps a history) |
| `screen_rank` | decision | its hidden pre-shuffle selection rank on that pass's screen (#1 is top priority) |
| `screen_tier` | decision | v6 screen priority tier (1=filings, 2=earnings, 3=live/theme shocks, 4=chart, 5=stretched) |
| `screen_size` | decision | how many candidates the screen passed to the judge |
| `screen_score` | decision | the screen's score |
| `setup_hits` | decision | how many names hit this setup on that screen, before the per-setup cap |
| `setup_dropped` | decision | how many of those the per-setup cap dropped |
| `spy_ret_1d` | decision | SPY's return on the screen's last session |
| `iwm_ret_1d` | decision | IWM's (Russell 2000) return on the screen's last session; small-cap book only |
| `regime` | decision | the screen's market-regime notes, joined by ' | ' |
| `atr_pct` | decision | average true range as a share of price |
| `rsi` | decision | 14-day RSI |
| `ret_1d` | decision | return on the last session |
| `ret_5d` | decision | return over 5 sessions |
| `ret_20d` | decision | return over 20 sessions |
| `vol_ratio` | decision | volume against its average |
| `dist20_atr` | decision | distance from the 20-day average, in ATRs |
| `trend` | decision | up, down or mixed (50-day against 200-day) |
| `tightness` | decision | recent daily range against the 50 sessions before (under 0.75: quiet before it moved) |
| `usd_volume` | decision | average daily dollar volume |
| `overnight_move_atr` | decision | overnight move, in ATRs (night passes) |
| `live_move_atr` | decision | move at the pass's live price, in ATRs |
| `hedge` | decision | the hedge the screen suggested |
| `hedge_corr` | decision | 60-day correlation with that hedge |
| `hedge_beta` | decision | 60-day beta to that hedge |
| `hedge_weak` | decision | True when no hedge moves with it much |
| `next_earnings` | decision | next earnings date the screen knew of |
| `biotech` | decision | small-cap book: True when the stock is tagged biotech (binary trial or FDA gap risk); blank in the main book |
| `smallcap_warning` | decision | small-cap book: the screen's base-rate warning (a heavy-volume up spike with no filing tends to fade); blank otherwise |
| `decision` | decision | take or pass |
| `conviction` | decision | 1-5 |
| `p_win` | decision | the judge's chance the plan makes money, 5-95 (required from v5) |
| `scale` | decision | conviction scale: 1 before Conviction v2, 2 from v5 |
| `rank` | decision | the judge's rank among the pass's verdicts |
| `ranked` | decision | how many verdicts the pass ranked |
| `legs` | decision | what the plan holds, as text |
| `structure` | decision | pair (long and short legs), outright_long, outright_short, or none (no legs) |
| `long_legs` | decision | tickers held long, space-separated |
| `short_legs` | decision | tickers held short, space-separated |
| `n_long` | decision | how many long legs |
| `n_short` | decision | how many short legs |
| `hedge_legs` | decision | in a pair, the legs on the other side from `direction` (the hedge); blank for an outright trade |
| `custom` | decision | True when the judge changed the default legs or plan |
| `horizon_days` | decision | planned hold, sessions |
| `stop_pct` | decision | the plan's stop, percent loss on the spread |
| `through_earnings` | decision | the judge's note when the plan holds through earnings |
| `leg_corr` | decision | 60-day correlation of the plan's two sides |
| `leg_beta` | decision | 60-day beta of the plan's two sides |
| `reasoning_recorded` | decision | True when the structured reasoning (what changed, story, chart, coming, case against) was recorded |
| `research_agents` | decision | research agents that covered the name in that pass |
| `research_searches` | decision | web searches on the name, over its agents |
| `research_reads` | decision | pages read on the name, over its agents |
| `research_chars` | decision | length of the agents' reports on the name |
| `reason` | decision | the judge's reason |
| `wrong_if` | decision | what would prove it wrong |
| `screen_why` | decision | the screen's one-line why |
| `plan_status` | outcome | open, stopped, time or unpriced |
| `settled` | outcome | True once the plan has finished and its time limit has passed: what the tests count |
| `plan_bps` | outcome | the plan's result, basis points before costs (blank until it finishes) |
| `plan_r` | outcome | the plan's result in R-multiples (plan_bps / 100 / |stop_pct|), for equal-risk comparison across stop widths |
| `plan_so_far_bps` | outcome | the plan's mark while open |
| `plan_best_bps` | outcome | best point along the way |
| `plan_worst_bps` | outcome | worst point along the way |
| `plan_sessions` | outcome | sessions scored so far |
| `plan_exit` | outcome | the session it finished |
| `plan_due` | key | the session its time limit ends (known at record time; for splitting by date) |
| `plan_note` | outcome | how it ended |
| `spy_bps` | outcome | the benchmark over the same days: SPY in the main book, IWM (Russell 2000) in the small-cap book; `benchmark` names it. The name stays spy_bps so the main book's history keeps one column |
| `benchmark` | outcome | the ETF `spy_bps` measured: SPY or IWM (blank until the plan finishes) |
| `default_plan_bps` | outcome | the same verdict scored on the default legs and plan: the like-for-like take-vs-pass number |
| `outright_bps` | outcome | scored without its hedge |
| `hedged_bps` | outcome | scored with its hedge |
| `spread_at_pass` | decision | widest leg's bid-ask spread, as a share of the midpoint, when the order job handled the pass (paper/spreads.py; from 2026-11-29) |
| `tradeable_at_pass` | decision | every leg quoted inside the entry limit of the session trading then (0.5% regular and overnight, 2% extended); blank when not measured or the gateway failed |
| `spread_next_open` | outcome | night passes: widest leg spread at 8:35 AM CT, when night takes too wide overnight enter |
| `tradeable` | outcome | could the book have entered it the way it enters takes: True, False, or blank for unknown. Count replays where True; a False was never available at the replay's price |
| `tradeable_source` | outcome | fill (a take traded, or was passed on for its spread), measured (the spread looks), or unknown (no look; everything before 2026-11-29 but the takes' fills) |
| `fill_status` | outcome | filled or unfilled (takes only) |
| `unfilled_reason` | outcome | why a take didn't fill: gateway fault, spread or liquidity, capital cap |
| `trade_id` | outcome | the book's trade id (an outcome: only a take that filled has one) |
| `trade_state` | outcome | open or closed |
| `entry_date` | outcome | session it entered |
| `exit_date` | outcome | session it exited |
| `notional_usd` | outcome | dollars on, as filled |
| `notional_planned` | outcome | dollars a side the order job sized the take at, filled or not (none when a cap dropped it first) |
| `as_planned` | outcome | in the as-planned book: it filled, or only a gateway fault kept it out (a take the spread limit, the chase limit or a cap kept out is not) |
| `as_planned_entry` | outcome | the planned entry: `pass` (the pass's marks) or `spread` (the quotes of its first orders, after waiting on the spread rule) |
| `as_planned_bps` | outcome | plan result from the planned entry so far, basis points, before costs |
| `as_planned_usd` | outcome | as_planned_bps on notional_planned, dollars, before costs |
| `pnl_usd` | outcome | profit or loss after commissions, dollars |
| `commission_usd` | outcome | commissions, dollars |
| `paper_bps` | outcome | real result after commissions, basis points of notional (closed trades) |
| `paper_r` | outcome | closed trade real result in R-multiples (paper_bps / 100 / |stop_pct|) |
| `slippage_bps` | outcome | real result against the book's own model of entry and exit prices |
| `exit_reason` | outcome | why it closed: stop, time limit, review, close job |
| `managed` | outcome | early exit or extended, when a pass's review changed the plan |
| `tag` | outcome | post-mortem tag: right_reason, right_luck, thesis_broke or noise |
| `lesson` | outcome | post-mortem lesson |
| `fills` | outcome | each leg as filled: side shares symbol entry -> exit |
| `filled_structure` | outcome | the shape the book actually held: pair, outright_long or outright_short (a pair whose hedge never filled shows as outright); blank if nothing filled |
