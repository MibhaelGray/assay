"""Named execution profiles so Assay can run isolated books on the same codebase.

Default profile (`swing`):
  - Full 1,924-name universe (large/mid, foreign, smallmid, ETFs), SPY benchmark/default hedge
  - 3 daily passes (night, morning, midday) + live IBKR paper trading (`journal/`)

Small-cap profile (`smallcap`, activated via `fr --profile smallcap ...` or `FR_PROFILE=smallcap`):
  - Dedicated US operating small-cap universe ($250M-$2.5B, >=$5M/day ADV, strict non-operating hygiene)
  - IWM (Russell 2000) benchmark and fallback hedge (sector/industry ETF when 60d corr >= 0.50)
  - 2 regular-hours passes only (morning 8:55 AM CT, midday 12:15 PM CT — skips noisy overnight venues)
  - Disclosure-first tuning (lower Form 4 bar: $50k single / $25k cluster; Channel A ERV boost; no-news spike base-rate warning)
  - Isolated journal (`journal_smallcap/`) and `data/smallcap/` drafts/packets/logs/features/replays
  - Shadow-scored by default (live pass-time marks + real IBKR bid/ask spread + IBKR borrow fee logging + 5m-bar stop replay)
    so it never collides with the main $1M IBKR paper account unless explicitly enabled with its own account.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Profile:
    name: str
    title: str
    journal_dir: str
    drafts_dir: str
    packets_dir: str
    logs_dir: str
    features_dir: str
    replays_dir: str
    benchmark: str
    default_hedge: str
    min_hedge_corr: float
    min_dollar_volume: float
    min_atr_pct: float
    max_candidates: int
    slots: tuple[str, ...]
    prompt_prefix: str
    live_orders: bool
    form4_single_min: float
    form4_cluster_min: float
    channel_a_erv_boost: float
    alert_prefix: str

    @property
    def drafts_path(self) -> Path:
        return Path(self.drafts_dir)

    @property
    def packets_path(self) -> Path:
        return Path(self.packets_dir)

    @property
    def logs_path(self) -> Path:
        return Path(self.logs_dir)

    @property
    def features_path(self) -> Path:
        return Path(self.features_dir)

    @property
    def replays_path(self) -> Path:
        return Path(self.replays_dir)


SWING = Profile(
    name="swing",
    title="Assay Swing Book",
    journal_dir="journal",
    drafts_dir="data/pass-drafts",
    packets_dir="data/pass-packets",
    logs_dir="data/pass-logs",
    features_dir="data/features",
    replays_dir="data/replays",
    benchmark="SPY",
    default_hedge="SPY",
    min_hedge_corr=0.40,
    min_dollar_volume=15e6,
    min_atr_pct=0.01,
    max_candidates=25,
    slots=("night", "late", "late2", "late3", "late4", "morning", "midday"),
    prompt_prefix="swing",
    live_orders=True,
    form4_single_min=100_000.0,
    form4_cluster_min=50_000.0,
    channel_a_erv_boost=0.0,
    alert_prefix="",
)

SMALLCAP = Profile(
    name="smallcap",
    title="Assay Small-Cap Book",
    journal_dir="journal_smallcap",
    drafts_dir="data/smallcap/pass-drafts",
    packets_dir="data/smallcap/pass-packets",
    logs_dir="data/smallcap/pass-logs",
    features_dir="data/smallcap/features",
    replays_dir="data/smallcap/replays",
    benchmark="IWM",
    default_hedge="IWM",
    min_hedge_corr=0.50,
    min_dollar_volume=5e6,
    min_atr_pct=0.015,
    max_candidates=20,
    slots=("morning", "midday"),
    prompt_prefix="smallcap",
    live_orders=False,
    form4_single_min=50_000.0,
    form4_cluster_min=25_000.0,
    channel_a_erv_boost=0.40,
    alert_prefix="[SmallCap] ",
)

PROFILES: dict[str, Profile] = {SWING.name: SWING, SMALLCAP.name: SMALLCAP}


def get(name: str | None = None) -> Profile:
    key = (name or os.environ.get("FR_PROFILE") or "swing").strip().lower()
    if key not in PROFILES:
        raise ValueError(f"unknown profile {key!r}; expected one of: {', '.join(sorted(PROFILES))}")
    return PROFILES[key]


def active() -> Profile:
    return get()


def is_smallcap() -> bool:
    return active().name == "smallcap"


def apply(name: str) -> Profile:
    """Activate a profile in os.environ and synchronize any already-imported path globals."""
    import sys

    prof = get(name)
    os.environ["FR_PROFILE"] = prof.name
    jdir = Path(os.environ.get("FR_JOURNAL_DIR") or prof.journal_dir) if prof.name == "swing" else Path(prof.journal_dir)
    if prof.name != "swing" and os.environ.get("FR_JOURNAL_DIR", "") in ("", "journal"):
        os.environ["FR_JOURNAL_DIR"] = prof.journal_dir
    elif prof.name == "swing" and os.environ.get("FR_JOURNAL_DIR") == SMALLCAP.journal_dir:
        os.environ["FR_JOURNAL_DIR"] = SWING.journal_dir
        jdir = Path(SWING.journal_dir)
    else:
        jdir = Path(os.environ.get("FR_JOURNAL_DIR") or prof.journal_dir)

    if (m := sys.modules.get("factor_rotation.journal")) is not None:
        m.JOURNAL = jdir
    if (m := sys.modules.get("factor_rotation.paper.book")) is not None:
        m.ROOT = jdir / "paper"
        m.HALT = m.ROOT / "HALT"
    if (m := sys.modules.get("factor_rotation.caps")) is not None:
        m.PATH = jdir / "reference" / "market_caps.json"
    if (m := sys.modules.get("factor_rotation.earnings")) is not None:
        m.PATH = jdir / "reference" / "earnings.json"
    if (m := sys.modules.get("factor_rotation.paper.packets")) is not None:
        m.ROOT = prof.packets_path
    if (m := sys.modules.get("factor_rotation.paper.features")) is not None:
        m.ROOT = prof.features_path
    if (m := sys.modules.get("factor_rotation.paper.replay")) is not None:
        m.ROOT = prof.replays_path
    if (m := sys.modules.get("factor_rotation.passes")) is not None:
        m.DRAFTS = prof.drafts_path
        m.LOGS = prof.logs_path
    return prof
