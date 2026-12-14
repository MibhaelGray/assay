"""Whether each verdict could have been traded: every leg's bid and ask from the gateway, for passes as well as takes.

Every verdict is scored by replaying its plan from the price when its pass was acted on (learn.py), whether or not
the book got in. That is fair when the book could have got in and the plumbing failed (a gateway fault), and not
when the market wasn't offering a price the book trades at (a spread too wide). The owner, 2026-11-28: count what
we could have traded, never what the market wouldn't let us trade, and judge takes and passes by the same rule.
Passes are never tried, so whether a fill happened can't be that rule. This file measures it instead, the same
way for every verdict:

    journal/paper/spreads/<session>.json
        passes.<pass>.at_pass     the first look, as soon as the order job has handled the pass: each leg's bid
                                  and ask in whatever session is trading, and the entry limit there
        passes.<pass>.next_open   night passes only: a second look at 8:35 AM CT, when the order job enters night
                                  takes that were too wide overnight

`keep()` runs after each order-job run (cli `fr paper enter`), never before or inside it, so it can't delay or
block an order. It only reads quotes. No pass reads this file (passes.py's deny list): it is a record, not
something the judge sees, so adding it changed no version.
"""

import asyncio
import json
import logging
from datetime import datetime

from .. import profiles
from ..config import NY
from . import book, entries, proposals, rules
from .gateway import CANARY, SHADOW_SPREADS_CLIENT_ID, gateway_books

log = logging.getLogger(__name__)

TRIES = 3          # looks at one moment before giving up on it (a gateway that answered nothing)
TIMEOUT = 90       # seconds for one look


def path(session):
    return proposals.root() / "spreads" / f"{session}.json"


def load(session) -> dict | None:
    p = path(session)
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except (OSError, ValueError):
        return None


def _legs(props: list[dict]) -> list[str]:
    """Every leg of every verdict, and each verdict's default hedge (the replay scores it hedged both ways)."""
    hedges = {h for p in props if (h := (p.get("signal") or {}).get("hedge"))}
    return sorted({s for p in props for s in [*p["long"], *p["short"]]} | hedges)


def due(doc: dict | None, handled: list[str], now: datetime, where: str | None) -> list[tuple[str, str]]:
    """(pass, "at_pass" or "next_open") looks owed now."""
    if not where:
        return []
    looks = (doc or {}).get("passes", {})
    out = []
    for kind in handled:
        got = looks.get(kind, {})
        first = got.get("at_pass")
        if not first or (first.get("why") and first.get("tries", 1) < TRIES and first.get("venue") == where):
            out.append((kind, "at_pass"))
        nxt = got.get("next_open")
        if (kind in proposals.NIGHT_KINDS and where == "regular" and now.time() >= entries.REGULAR_ENTRY_START
                and (not nxt or (nxt.get("why") and nxt.get("tries", 1) < TRIES))):
            out.append((kind, "next_open"))
    return out


async def keep(now: datetime | None = None, quotes=None, client_id: int | None = None) -> list[tuple[str, str]]:
    """Take the looks that are due for the session the order job is working on. Returns what it recorded."""
    now = now or datetime.now(NY)
    session = entries.entry_session(now)
    where = entries.venue(now)
    state = entries.load(session)
    doc = load(session)
    todo = due(doc, (state or {}).get("handled", []), now, where)
    if not todo:
        return []
    props = (proposals.load(session) or {}).get("proposals", [])
    legs = {kind: _legs([p for p in props if p.get("pass") == kind]) for kind, _ in todo}
    asked = sorted({s for v in legs.values() for s in v} | {CANARY})
    if client_id is None and not profiles.active().live_orders:
        client_id = SHADOW_SPREADS_CLIENT_ID
    try:
        fetch = quotes or (lambda s, o: gateway_books(s, o, client_id=client_id))
        books, missing = await asyncio.wait_for(fetch(asked, where == "overnight"), TIMEOUT)
    except Exception as e:  # noqa: BLE001 - a failed look is tried again, and never touches the orders
        books, missing = {}, {s: f"the gateway couldn't be asked ({type(e).__name__})" for s in asked}
    working = rules.spread_pct(books.get(CANARY)) is not None
    doc = doc or {"session": session.isoformat(), "passes": {}}
    for kind, moment in todo:
        prev = doc["passes"].get(kind, {}).get(moment) or {}
        rec = {"at": now.isoformat(timespec="seconds"), "venue": where, "limit": entries.spread_limit(where),
               **({"atr_scaled": True} if where == "regular" else {}),
               "gateway_ok": working,
               "books": {s: [round(b, 4) for b in books[s]] for s in legs[kind] if rules.spread_pct(books.get(s)) is not None},
               "missing": {s: missing.get(s) or "no bid and ask" for s in legs[kind] if rules.spread_pct(books.get(s)) is None}}
        if not working:
            rec["why"] = "the gateway gave no usable SPY quote, so nothing here says whether a leg was trading"
            rec["tries"] = prev.get("tries", 0) + 1
        doc["passes"].setdefault(kind, {})[moment] = rec
    book._write(path(session), doc)
    return todo


# ---- Reading it back (dataset.py) --------------------------------------------------------------------------------
def _look(rec: dict | None, legs: list[str], atr_pct: float | None = None) -> tuple[bool | None, float | None]:
    """(tradeable, widest leg's spread) at one look. None when the look says nothing: no look, or a gateway fault."""
    if not rec or rec.get("why") or not legs:
        return None, None
    spreads = [rules.spread_pct(tuple(rec["books"][s])) if s in rec["books"] else None for s in legs]
    if any(s is None for s in spreads):
        return (False if rec.get("gateway_ok") else None), None   # SPY quoted and a leg not: no market for that leg
    widest = max(spreads)
    lim = entries.spread_limit("regular", atr_pct) if (rec.get("atr_scaled") and rec.get("venue") == "regular") else rec["limit"]
    return widest <= lim, round(widest, 5)


def verdict(p: dict, doc: dict | None, fill_status: str | None = None, unfilled_reason: str | None = None) -> dict:
    """One verdict's tradeability. `tradeable` is the answer to use: True when the book could have entered it the
    way it enters takes (at the pass, or for a night pass by 8:35 AM CT), False when the market's spread wouldn't
    let it, None when nobody knows (no look was taken, or the gateway failed).

    A take's own fill settles it either way: it traded, or the order job passed on it for its spread. A take the
    gateway failed on or the capital cap skipped is judged by the look, like a pass."""
    legs = [*p["long"], *p["short"]]
    nums = ((p.get("signal") or {}).get("numbers") or {})
    atr_pct = nums.get("atr_pct") or nums.get("sd_20d")
    looks = ((doc or {}).get("passes") or {}).get(p.get("pass"), {})
    at, at_spread = _look(looks.get("at_pass"), legs, atr_pct=atr_pct)
    nxt, nxt_spread = _look(looks.get("next_open"), legs, atr_pct=atr_pct) if p.get("pass") in proposals.NIGHT_KINDS else (None, None)
    out = {"spread_at_pass": at_spread, "tradeable_at_pass": at, "spread_next_open": nxt_spread}
    if fill_status == "filled":
        return {**out, "tradeable": True, "tradeable_source": "fill"}
    if fill_status == "unfilled" and unfilled_reason == "spread_liquidity":
        return {**out, "tradeable": False, "tradeable_source": "fill"}
    if at is True or nxt is True:
        return {**out, "tradeable": True, "tradeable_source": "measured"}
    night = p.get("pass") in proposals.NIGHT_KINDS
    if at is False and (not night or nxt is False):
        return {**out, "tradeable": False, "tradeable_source": "measured"}
    return {**out, "tradeable": None, "tradeable_source": "unknown"}
