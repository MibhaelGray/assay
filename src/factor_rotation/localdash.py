"""A local copy of the Assay dashboard.

dashboard/page.html is the same page published to claude.ai. Online, the Dashboard runtime supplies the
`dash` API, the design tokens and the data files; here dashboard/shim.js and dashboard/tokens.css stand in,
and tonight's market rows are embedded, so the result opens straight from disk with no server.
The one outside dependency is d3 from a CDN, so charts need a network connection.

The page has two looks. Ledger (dashboard/ledger.css laid over the page: ivory paper, the logo's navy and brass)
is the default since 2026-11-29, here and on the public site (publish.py). Classic is the page's own dark
styling: it stays beside the local copy as dashboard/classic.html.
"""

import base64
import json
import logging
from datetime import date
from pathlib import Path

from . import journal

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DASHBOARD = ROOT / "dashboard"
DEFAULT_OUT = DASHBOARD / "local.html"
CLASSIC_OUT = DASHBOARD / "classic.html"
LOOKS = ("ledger", "classic")
D3 = "https://cdnjs.cloudflare.com/ajax/libs/d3/7.9.0/d3.min.js"
LEDGER_FONTS = "https://fonts.googleapis.com/css2?family=Source+Serif+4:opsz,wght@8..60,400;8..60,600&display=swap"
# Chart lines for the Ledger look: the logo's navy first, then brass, then quieter hues that read on ivory.
LEDGER_COLORS = ["#13294B", "#9A7430", "#2F7F86", "#7A4E7E", "#B5562B", "#5E6B85", "#6F7A2E", "#8A8F9C"]


def _latest_brief() -> date | None:
    briefs = sorted((journal.JOURNAL / "briefs").glob("*.json"))
    return date.fromisoformat(briefs[-1].stem) if briefs else None


def _market_rows(as_of: date | None, workers=None) -> tuple[list[dict] | None, str]:
    """The market rows, from the latest stored bars unless a date is asked for, or None with the reason when they
    can't be built here (no brief yet, or no bars on this disk)."""
    if _latest_brief() is None:
        return None, "no brief in journal/briefs"
    try:
        from . import market
        rows = market.build(as_of, workers)
        return rows, f"data through {rows[0]['as_of']}"
    except Exception as e:  # missing market data on this machine shows as a failed panel, not a failed build
        log.warning("market_rows_failed as_of=%s error=%r", as_of, e)
        return None, f"market rows unavailable for {as_of}: {e}"


def _replay_data() -> dict | None:
    """Load the offline Replay Lab leaderboard + locked holdout vault status when present on this disk."""
    reg_p = ROOT / "data" / "replays" / "registry.json"
    if not reg_p.exists():
        return None
    try:
        reg = json.loads(reg_p.read_text())
    except (OSError, ValueError) as e:
        log.warning("replay_registry_failed error=%r", e)
        return None
    try:
        from .paper import lab
        reg["vault"] = lab.vault_status()
        reg["queue"] = lab.load_queue()
    except Exception as e:  # noqa: BLE001
        log.warning("replay_lab_status_failed error=%r", e)
    return reg


def _embed(obj) -> str:
    # Escape "</" so embedded text can't end the script element early.
    return json.dumps(obj, separators=(",", ":"), default=journal._json_default).replace("</", "<\\/")


def _ledger_head() -> str:
    """What the Ledger look adds to the same page: its stylesheet with the logo embedded, so the page still
    opens from any folder, and its chart colors."""
    logo = base64.b64encode((DASHBOARD / "assay-logo.svg").read_bytes()).decode()
    css = (DASHBOARD / "ledger.css").read_text().replace("url(assay-logo.svg)", f"url(data:image/svg+xml;base64,{logo})")
    return f"""<link rel="stylesheet" href="{LEDGER_FONTS}">
<style>
{css}
</style>
<script>window.dash.colors = {json.dumps(LEDGER_COLORS)};</script>
"""


def _html(page: str, market, replays=None, ledger: bool = False) -> str:
    payload = {"market": market}
    if replays is not None:
        payload["replays"] = replays
    return f"""<!doctype html>
<html lang="en"{' class="ledger"' if ledger else ''}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Assay</title>
<style>
{(DASHBOARD / "tokens.css").read_text()}
</style>
<script src="{D3}"></script>
<script>window.__DASH_DATA__ = {_embed(payload)};</script>
<script>
{(DASHBOARD / "shim.js").read_text()}
</script>
{_ledger_head() if ledger else ''}</head>
<body>
{page}
</body>
</html>
"""


def build(out: Path = DEFAULT_OUT, as_of: date | None = None, workers=None, look: str = "ledger") -> dict:
    if look not in LOOKS:
        raise ValueError(f"look must be one of {LOOKS}, not {look!r}")
    market, market_note = _market_rows(as_of, workers)
    replays = _replay_data()
    page = (DASHBOARD / "page.html").read_text()
    out.write_text(_html(page, market, replays=replays, ledger=look == "ledger"))
    if out == DEFAULT_OUT:  # the look before Ledger stays one address away and refreshes with the local copy
        CLASSIC_OUT.write_text(_html(page, market, replays=replays))
    return {"out": str(out), "market_rows": len(market) if market is not None else None,
            "market": market_note, "replays": len((replays or {}).get("experiments") or [])}
