"""The system's versions: which version of the judge and its research made each verdict.

The flywheel (PROJECT.md, "How the system gets better") compares each version against the one before it, so every
verdict has to say which version made it. Two things do that:

    the ledger (VERSIONS below)   the owner's labels, each with the first session it covers and what changed
    the fingerprint               stamped on every verdict as it is recorded (paper/daily.py): hashes of what the
                                  judge and its agents ran on, so a change that slipped in without a new label shows

The owner, 2026-11-28: everything before session 2026-11-30 is one bucket, "pre-v5", and versioning proper starts at
v5 (Conviction v2). A new label starts for a change to the judge or its research (the skill, the pass prompts, the
models or their effort). Execution, scoring, plumbing and bug fixes don't start one. Whether a screen change does
is still open, so the screen has its own hash in the fingerprint either way.

A label covers every session from its `from` up to the next label's. Add a label before the first pass it covers
records; never move one back over verdicts already recorded.
"""

import hashlib
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

VERSIONS = (
    {"label": "pre-v5", "from": None,
     "note": "Everything before Conviction v2: the restart (11-16) through the uninfluenced judge (11-27). One bucket; "
             "the session date on each verdict still splits it if ever needed."},
    {"label": "v5", "from": "2026-11-30",
     "note": "Conviction v2 (scale 2): 4 and 5 redefined and sized 1.5x and 2x, p_win 5-95 required on every verdict. "
             "Judge Fable 5.2 at high effort; research agents Sonnet 5.5 at medium; uninfluenced (no lessons, no learn output). "
             "The agent brief offers `fr quotes` (latest price and day's move for any symbols) as an option, not an instruction. "
             "The screen's universe gains a small/mid tier from the first v5 pass: about 200 operating companies worth $600M to $3B "
             "trading $25M a day or more (smallmid.py), tagged `tier` on every verdict. Every verdict also carries the stock's "
             "`market_cap` (caps.py), and every live screen saves all of its hits, listed or not, for scoring "
             "(journal/screens/hits, paper/hits.py); neither is shown to a pass."},
    {"label": "v6", "from": "2026-11-30",
     "note": "Hit-list redesign and ATR-relative stop ceiling (from 2026-11-30 morning; 2026-11-30 night stays stamped v5). "
             "Selection drops the `WEIGHTS + strength/6` formula for explicit priority tiers (filings -> earnings -> live/theme shocks -> chart), "
             "freshness-first (`run == 1`), seeded tie-break, and shuffled live presentation with hidden `screen_rank`. "
             "Stretched family moves to 0 judged slots (scored in hits.csv only); overnight/extended thematic baskets earn 1 slot per theme with overlap collapse; "
             "foreign Form 6-K + residual move joins Door 1 (edgar.py). Plumbing fixes: daily-bar gap detection/repair + unfrozen baskets, "
             "midpoint + $25k `_trading` overnight pricing, reaction-day `earnings_report` direction, and 3-session rejudge window. "
             "Stop ceiling scales ATR-relatively `max(8%, min(2*ATR, 15%))` with `STOP_RANGE=(2, 15)` and R-multiples (`plan_r`, `paper_r`) in the dataset. "
             "Shadow-logs beta-adjusted overnight gap-z, beta-adjusted relative strength, and 60-day ATR in hits.csv."},
    {"label": "v7", "from": "2026-12-03",
     "note": "2-Stage Map-Reduce chunk1 live judge (`sonnet_cal_both_chunk1`, from 2026-12-03 morning; 2026-12-03 night stays stamped v6). "
             "After research agents finish and pass `fr paper depth`, `fr paper judge <slot>` freezes the agent reports, extracts point-in-time "
             "5m microstructure features (`--micro`), and runs hermetic 2-stage judging on Sonnet 5.5 (medium): Stage 1 evaluates each candidate "
             "independently (`chunk_size=1`, zero context rot or list-order bias) with the `calibrated` rubric, Market Context essay (5,000ch), "
             "1-line point-in-time 5m microstructure (`open->close`, `first-30m`, `final-hr vol`, `pm drift`), 1-line 5y technical regime "
             "(`60d ATR pctl`, `ATR%/d`, `% from 52w high`, `% vs 200d MA`, `20d extremes`), and single lean research report (2,400ch); Stage 2 "
             "deterministically ranks all Stage-1 cards `1..N` and deduplicates overlapping theme bets. Orchestrator (Fable 5.2 high) still handles "
             "open-trade reviews (`fr paper desk`), post-mortems, and recording via `fr paper propose`. Live `edgar_8k_catalyst` restricted to proven "
             "continuation tags 1.01 and 2.01."},
    {"label": "v8", "from": "2026-12-07",
     "note": "v8 Two-Channel Screener + Stage-0 Headline Bouncer + Submodular ERV Selection (`screen_v8.py`) AND v8_jury 3-Ballot Unanimous "
             "Consensus Live Judge (`jury.py`, live from 2026-12-07 night). Screener replaces the 25-setup boolean zoo, rigid tiers, SHA-256 "
             "tie-break, peer_readthrough, standalone baskets, and in_basket folding with two orthogonal operating-stock channels (Channel A: "
             "earnings + rare structural SEC filings; Channel B: unified Tape Surprise Energy ellipse over sector-adjusted residual return + "
             "abnormal volume, with ATR >= 1.0% and 8-K 3.01 buyout hygiene), a ~$0.05 zero-tool Stage-0 Headline Bouncer (Sonnet 5.5 low), "
             "unified Expected Research Value (ERV), and greedy submodular sector/hedge diversity with dynamic early stopping. Coordinated basket "
             "moves move to `MARKET.md` as read-only macro context; `MAX_FORM4_FETCH` raised to 400. Live judge (`fr paper judge <slot>`) moves "
             "from v7 2-stage chunk1 to pure `v8_jury`: 3 parallel Sonnet 5.5 (medium) ballots in forward/shuffled/reverse candidate order, "
             "calibrated rubric + Market Context + 5m micro + 5y regime + 2,400-char lean reports, taking strictly on 3/3 unanimous consensus "
             "(conviction 3 on unanimous takes; majority hedge choice; passes ranked by vote count then average p_win)."},
    {"label": "v9", "from": "2026-12-08",
     "note": "v9 Primary Meridian Judge + Live Primary Data-Lake Integration (from 2026-12-08 morning; 2026-12-08 night stays stamped v8). "
             "Promotes replay-validated `v9_primary` (`meridian_v9` rubric + PIT primary Meridian dossier + fixed `jury.py` prompt ordering with "
             "Judging Instructions after Candidates; +177.5 bp / 59.4% win / +0.205 IC across 16 paired passes, +353.8 bp / 71.4% win on 8-pass "
             "Holdout Vault vs +125.4 bp / +321.3 bp Control). Live `jury.judge_live_jury` feeds strictly public PIT Meridian primary data "
             "(FRED HY/IG credit & VIX/VXV regime, Sharadar SF1 ART/ARQ FCF yield / cash runway / YoY dilution, 424B5/S-3ASR offerings, 8-K 3.02/4.01/4.02/NT "
             "distress) under the `meridian_v9` guardrails (FCF/dilution quality, no blind 52w-low cash-burn shorts, 8-K 3.02 vs 424B5 long-trap, "
             "biotech PIPE inversion guard, credit-stress caution, 1.5x-2.0x ATR stops). Live screens add 8-K 3.02 to Channel A, deterministic Sharadar "
             "ACTIONS M&A/delist kills, offering/distress/runway alerts, and SMID 10-Q extractions in `<SYMBOL>.md`; small-cap universe strips "
             "non-operating REITs/SPACs/BDCs via `security_master`. IBKR borrow velocity, FINRA SI/DTC, Nasdaq consensus, and OPRA IV remain strictly shadow/replay-only."},
)

# What each part of the fingerprint hashes, relative to the repository.
PARTS = {
    "skill": [".claude/skills/swing-pass", "src/factor_rotation/paper/replay.py", "src/factor_rotation/paper/jury.py"],  # judge instructions & v8_jury engine
    "prompts": ["deploy/passes"],                      # what each headless pass is started with
    "screen": ["src/factor_rotation/screen.py", "src/factor_rotation/screen_v8.py",
               "src/factor_rotation/meridian.py", "src/factor_rotation/universe.py",
               "src/factor_rotation/index_stocks.json", "src/factor_rotation/foreign_stocks.json",
               "src/factor_rotation/smallmid_stocks.json",
               "src/factor_rotation/paper/packets.py"],
    "sizing": ["src/factor_rotation/paper/rules.py", "src/factor_rotation/paper/proposals.py"],
}
SYSTEM = ("skill", "prompts", "models", "sizing")      # what the version's id is made of: the judge and its research
# The small-cap book (profiles.py, FR_PROFILE=smallcap) shares the code above but has its own universe, settings and
# pass prompts. Each book hashes only its own prompts, so editing one book's prompts never moves the other's id; the
# small-cap book also hashes its universe and settings (profiles.py holds its prompt prefix, so it counts as prompts).
SMALLCAP_PROMPT = "smallcap-"                          # deploy/passes files that belong to the small-cap book
SMALLCAP_PARTS = {
    "prompts": ["src/factor_rotation/profiles.py"],
    "screen": ["src/factor_rotation/smallcap.py", "src/factor_rotation/smallcap_stocks.json", "src/factor_rotation/profiles.py"],
}


def book_parts() -> dict[str, list[str]]:
    """PARTS for the active book: the small-cap book adds SMALLCAP_PARTS."""
    from .. import profiles
    out = {k: list(v) for k, v in PARTS.items()}
    if profiles.is_smallcap():
        for k, extra in SMALLCAP_PARTS.items():
            out[k] += extra
    return out


def _mine(f: Path) -> bool:
    """Whether a deploy/passes prompt belongs to the active book."""
    from .. import profiles
    if f.parent != REPO / "deploy" / "passes":
        return True
    return f.name.startswith(SMALLCAP_PROMPT) == profiles.is_smallcap()


def label(session: str) -> str:
    """The version a session belongs to."""
    out = VERSIONS[0]["label"]
    for v in VERSIONS:
        if v["from"] is None or session >= v["from"]:
            out = v["label"]
    return out


def _files(rel: str) -> list[Path]:
    p = REPO / rel
    if p.is_dir():
        return sorted(f for f in p.rglob("*") if f.is_file() and "__pycache__" not in f.parts and not f.name.startswith(".")
                      and _mine(f))
    return [p] if p.exists() else []


def _hash(rels: list[str]) -> str | None:
    h, seen = hashlib.sha256(), False
    for rel in rels:
        for f in _files(rel):
            h.update(str(f.relative_to(REPO)).encode() + b"\0" + f.read_bytes() + b"\0")
            seen = True
    return h.hexdigest()[:12] if seen else None


def _commit() -> str | None:
    try:
        head = subprocess.run(["git", "rev-parse", "--short=10", "HEAD"], cwd=REPO, capture_output=True, text=True, timeout=10)
        if head.returncode:
            return None
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "src", ".claude", "deploy"],
                               cwd=REPO, capture_output=True, text=True, timeout=10)
        return head.stdout.strip() + ("+edits" if dirty.stdout.strip() else "")
    except (OSError, subprocess.SubprocessError):
        return None


def models() -> dict:
    """What the judge and its agents run on. The headless pass sets these (passes.py); by hand they are None."""
    return {"judge_model": os.environ.get("FR_JUDGE_MODEL") or None,
            "judge_effort": os.environ.get("FR_JUDGE_EFFORT") or None,
            "agent_model": os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL") or None,
            "agent_effort": os.environ.get("FR_AGENT_EFFORT") or None}


def fingerprint() -> dict:
    """Stamped on every verdict as it is recorded. `id` changes only when the judge or its research changes (the
    skill, the prompts, the models, sizing): the same id on two verdicts means the same system judged them."""
    m = models()
    parts = {k: _hash(v) for k, v in book_parts().items()}
    parts["models"] = hashlib.sha256(repr(sorted(m.items())).encode()).hexdigest()[:12]
    sid = hashlib.sha256("|".join(f"{k}={parts[k]}" for k in SYSTEM).encode()).hexdigest()[:12]
    return {"id": sid, **parts, **m, "commit": _commit()}


def stamp(session: str) -> dict:
    """What daily.record adds to each verdict: its version and the fingerprint."""
    return {"version": label(session), "fingerprint": fingerprint()}
