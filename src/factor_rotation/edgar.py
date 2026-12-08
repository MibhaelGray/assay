"""SEC EDGAR filings for the swing book's disclosure door (free, no API key).

The SEC asks every automated client to identify itself in the HTTP User-Agent header
(https://www.sec.gov/os/accessing-edgar-data). Set SEC_USER_AGENT in .env (for example,
"Assay you@example.com"); it is sent only to sec.gov and never logged or written out.

Unlike per-company submissions loops (1,200+ requests), live screens query the SEC's EFTS full-text
search index by date range and form type (a handful of JSON calls, ~2-5 seconds total), match the
universe's CIKs from a daily-cached company_tickers.json, and cache parsed Form 4 XML files by
accession number so each Form 4 is fetched only once.
"""

import json
import logging
import math
import os
import re
from statistics import mean, median
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

from . import storage
from .config import settings

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
RATE = 8                      # SEC permits 10 requests/second; stay safely under it
TICKERS_TTL = 24 * 3600       # refresh ticker->CIK map once a day
SUBMISSIONS_TTL = 6 * 3600    # refresh per-company submissions list every 6 hours
PAGE_SIZE = 100
MAX_PAGES = 30                # safety cap on EFTS pagination per query (3,000 hits)
MAX_FORM4_FETCH = 400         # cap uncached Form 4 XML fetches in a single screen call (sized for ~1,900-stock universe)
FORM4_CACHE_DAYS = 30         # prune cached Form 4 parses older than this many days
FORM4_CACHE_VER = 2           # bump whenever parse_form4 extracts new XML fields
FORM4_SINGLE_MIN = 100_000.0  # one officer/director open-market buy
FORM4_CLUSTER_MIN = 50_000.0  # combined open-market buys by 2+ officers/directors
SEC_HOSTS = {"sec.gov", "www.sec.gov", "data.sec.gov", "efts.sec.gov"}
BOILERPLATE_STOP = re.compile(
    r"^\s*(?:forward[- ]looking statements|cautionary (?:note|statement) regarding forward|safe harbor statement|"
    r"reconciliation of gaap|non-gaap financial measures reconciliation|about [a-z0-9 .,&'-]{2,40}$)",
    re.I,
)
EX99_RE = re.compile(r"(?:ex|exhibit)?[-_.]?99[-_.]?1\b|ex99|earnings|release|press", re.I)
XBRL_TABLE_RE = re.compile(r"^R\d+\.htm$|^Financial_Report|^FilingSummary|index\.htm", re.I)
RULE_10B5_1_RE = re.compile(r"\b10b5[-–—]1\b", re.I)
PLAN_DATE_RE = re.compile(
    r"(?:adopted|entered into|established)(?:\s+on)?\s+"
    r"([A-Z][a-z]+\.?\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})",
    re.I,
)
CSUITE_RE = re.compile(
    r"\b(?:ceo|cfo|coo|chief executive|chief financial|chief operating|president|founder|chair(?:man|person)?)\b",
    re.I,
)

REPO = Path(__file__).resolve().parents[2]

INITIAL_13D = {"SCHEDULE 13D", "SC 13D"}
LATE_FORMS = {
    "NT 10-K": "late annual report notice (NT 10-K)",
    "NT 10-Q": "late quarterly report notice (NT 10-Q)",
}
# Tier 1: rare, high-signal material 8-K item codes (actionable without a price-move gate).
MATERIAL_8K = {
    "1.02": "termination of a material agreement (8-K 1.02)",
    "1.03": "bankruptcy or receivership (8-K 1.03)",
    "1.05": "material cybersecurity incident (8-K 1.05)",
    "2.04": "debt default or acceleration (8-K 2.04)",
    "2.05": "exit or restructuring costs (8-K 2.05)",
    "2.06": "material impairment (8-K 2.06)",
    "3.01": "delisting notice or listing-rule failure (8-K 3.01)",
    "3.02": "unregistered equity sale / private placement (8-K 3.02)",
    "4.01": "auditor change or resignation (8-K 4.01)",
    "4.02": "past financials can no longer be relied on (8-K 4.02)",
    "5.01": "change in control of registrant (8-K 5.01)",
}
MATERIAL_8K_LONG = {"5.01"}
# Tier 2: higher-volume catalyst 8-K items tracked in backfill/study; only empirically proven continuation
# tags (`LIVE_CATALYST_8K`: 1.01 +110bp 5d, 2.01 +233bp 5d) are promoted to live move-gated `edgar_8k_catalyst`.
LIVE_CATALYST_8K = {
    "1.01": "new material agreement (8-K 1.01)",
    "2.01": "completed acquisition or asset disposition (8-K 2.01)",
}
CATALYST_8K = {
    **LIVE_CATALYST_8K,
    "5.02": "executive or director departure/appointment (8-K 5.02)",
    "7.01": "Reg FD disclosure (8-K 7.01)",
    "8.01": "other material event (8-K 8.01)",
}
EARNINGS_ITEM = "2.02"

_lock = threading.Lock()
_last = [0.0]


def user_agent() -> str:
    """Contact header for sec.gov, from SEC_USER_AGENT in the environment or .env."""
    agent = os.environ.get("SEC_USER_AGENT")
    for path in (Path(".env"), REPO / ".env"):
        if agent or not path.is_file():
            continue
        for line in path.read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key == "SEC_USER_AGENT":
                agent = value.strip().strip('"')
                break
    if not agent:
        raise RuntimeError("SEC_USER_AGENT isn't set in .env; the SEC refuses requests with no contact header")
    return agent


def _get(url: str, timeout: int = 20, tries: int = 3) -> bytes:
    """Rate-limited GET to sec.gov with backoff on 429, 5xx, or transient network errors."""
    ua = user_agent()
    for attempt in range(tries):
        with _lock:
            wait = _last[0] + 1.0 / RATE - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
        time.sleep(1.5 * 2 ** attempt)
    raise RuntimeError("unreachable")


def _cache_dir() -> Path:
    return Path(settings().data_root) / "edgar"


def ticker_ciks(fetcher=_get) -> dict[str, int]:
    """Normalized ticker -> SEC CIK integer, cached daily under data/edgar/tickers.json."""
    path = _cache_dir() / "tickers.json"
    if path.exists() and time.time() - path.stat().st_mtime < TICKERS_TTL:
        raw = json.loads(path.read_text())
    else:
        raw = json.loads(fetcher(TICKERS_URL))
        storage.atomic_write_text(path, json.dumps(raw))
    out: dict[str, int] = {}
    for row in raw.values():
        t = str(row["ticker"]).upper()
        cik = int(row["cik_str"])
        out[t] = cik
        if "-" in t:
            out.setdefault(t.replace("-", "."), cik)
            out.setdefault(t.replace("-", " "), cik)
    return out


def _efts_hits(forms: str, start: date, end: date, fetcher=_get) -> tuple[list[dict], bool]:
    """Paginate SEC EFTS search-index for `forms` between `start` and `end` (inclusive).
    Returns (hits, truncated) where `truncated` is True if MAX_PAGES was reached before `total`."""
    hits: list[dict] = []
    truncated = False
    for page in range(MAX_PAGES):
        q = urllib.parse.urlencode({
            "forms": forms,
            "dateRange": "custom",
            "startdt": start.isoformat(),
            "enddt": end.isoformat(),
            "from": page * PAGE_SIZE,
            "size": PAGE_SIZE,
        })
        payload = json.loads(fetcher(f"{EFTS_URL}?{q}"))
        batch = (payload.get("hits") or {}).get("hits") or []
        hits.extend(batch)
        total = ((payload.get("hits") or {}).get("total") or {}).get("value", 0)
        if not batch or len(hits) >= total:
            break
        if page == MAX_PAGES - 1 and len(hits) < total:
            truncated = True
            log.warning("edgar_efts_truncated forms=%s got=%d total=%d", forms, len(hits), total)
    return hits, truncated


def _doc_url(cik: int, hit_id: str, adsh: str) -> str:
    """Direct SEC archive URL from an EFTS hit's `_id` (`adsh:filename`) and issuer CIK."""
    doc = hit_id.split(":", 1)[1] if ":" in hit_id else ""
    if doc.startswith("xsl") and "/" in doc:
        doc = doc.split("/", 1)[1]
    acc = adsh.replace("-", "")
    return ARCHIVE_URL.format(cik=cik, acc=acc, doc=doc) if doc else f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"


def parse_form4(xml: bytes | str) -> dict:
    """Parse reporting owners, open-market buys (P/A) & sales (S/D), 10b5-1 plan flags, and stake changes from Form 4 XML."""
    root = ET.fromstring(xml)
    aff_10b5_1 = ((root.findtext("aff10b5One") or "").strip().lower() in ("1", "true"))

    footnotes: dict[str, str] = {}
    for fn in root.findall("footnotes/footnote"):
        fid = (fn.attrib.get("id") or "").strip()
        txt = "".join(fn.itertext()).strip()
        if txt:
            footnotes[fid or f"_fn{len(footnotes)}"] = txt

    all_fn_text = " ".join(footnotes.values())
    any_fn_10b5_1 = bool(RULE_10B5_1_RE.search(all_fn_text))
    m_plan = PLAN_DATE_RE.search(all_fn_text) if any_fn_10b5_1 else None
    plan_adopted = m_plan.group(1).strip() if m_plan else None

    owners = []
    for o in root.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        def _flag(k: str, rel=rel) -> bool:
            return ((rel.findtext(k) if rel is not None else None) or "").strip().lower() in ("1", "true")
        title = ((rel.findtext("officerTitle") if rel is not None else "") or "").strip()
        owners.append({
            "name": (o.findtext("reportingOwnerId/rptOwnerName") or "").strip(),
            "director": _flag("isDirector"),
            "officer": _flag("isOfficer"),
            "ten_pct": _flag("isTenPercentOwner"),
            "title": title,
            "c_suite": bool(CSUITE_RE.search(title)),
        })

    def _tx_10b5_1(tx: ET.Element) -> bool:
        if aff_10b5_1:
            return True
        fids = [el.attrib.get("id") for el in tx.findall(".//footnoteId") if el.attrib.get("id")]
        if fids:
            return any(bool(RULE_10B5_1_RE.search(footnotes.get(fid, ""))) for fid in fids)
        return any_fn_10b5_1

    buys, sales = [], []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = (tx.findtext("transactionCoding/transactionCode") or "").strip().upper()
        acq = (tx.findtext("transactionAmounts/transactionAcquiredDisposedCode/value") or "").strip().upper()
        if not ((code == "P" and acq == "A") or (code == "S" and acq == "D")):
            continue
        try:
            shares = float(tx.findtext("transactionAmounts/transactionShares/value") or 0)
            price = float(tx.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        if shares <= 0 or price <= 0:
            continue
        post_raw = tx.findtext("postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        try:
            post_shares = float(post_raw) if post_raw is not None and post_raw.strip() else None
        except ValueError:
            post_shares = None
        ownership = (tx.findtext("ownershipNature/directOrIndirectOwnership/value") or "").strip().upper() or None
        is_plan = _tx_10b5_1(tx)
        row = {
            "date": (tx.findtext("transactionDate/value") or "").strip(),
            "shares": shares,
            "price": price,
            "value": shares * price,
            "post_shares": post_shares,
            "ownership": ownership,
            "rule_10b5_1": is_plan,
        }
        if code == "P":
            if post_shares is not None:
                pre_shares = max(post_shares - shares, 0.0)
                row["new_position"] = pre_shares <= 0.0
                row["stake_increase_pct"] = round(shares / pre_shares, 4) if pre_shares > 0 else None
            else:
                row["new_position"] = False
                row["stake_increase_pct"] = None
            buys.append(row)
        else:
            sales.append(row)

    buy_10b5_1 = bool(buys) and all(b["rule_10b5_1"] for b in buys)
    return {
        "owners": owners,
        "buys": buys,
        "sales": sales,
        "rule_10b5_1": bool(aff_10b5_1 or buy_10b5_1),
        "plan_adopted": plan_adopted,
        "c_suite": any(o.get("c_suite") for o in owners),
    }


def fetch_offerings(symbols: list[str], as_of: date, lookback_days: int = 2, fetcher=_get) -> dict[str, list[dict]]:
    """Fetch recent 424B5 / 424B4 prospectus supplements (secondary offerings, block exits, ATM shelves) for forced-flow screening."""
    start = as_of - timedelta(days=lookback_days)
    try:
        t2c = ticker_ciks(fetcher)
    except Exception as e:  # noqa: BLE001
        log.warning("edgar_offerings_tickers_failed error=%r", e)
        return {}
    cik_to_sym: dict[int, str] = {}
    for sym in symbols:
        c = t2c.get(sym) or t2c.get(sym.replace(".", "-")) or t2c.get(sym.replace(" ", "-"))
        if c is not None:
            cik_to_sym.setdefault(c, sym)
    out: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    try:
        hits, _ = _efts_hits("424B5,424B4", start, as_of, fetcher)
    except Exception as e:  # noqa: BLE001
        log.warning("edgar_offerings_failed error=%r", e)
        return {}
    for h in hits:
        src = h.get("_source") or {}
        if src.get("sequence") != 1:
            continue
        form = (src.get("form") or "").upper()
        if form not in ("424B5", "424B4"):
            continue
        hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
        if not hit:
            continue
        sym, cik = hit
        adsh = src.get("adsh") or ""
        if (sym, adsh) in seen:
            continue
        seen.add((sym, adsh))
        fdate = src.get("file_date") or as_of.isoformat()
        url = _doc_url(cik, h.get("_id") or "", adsh)
        out.setdefault(sym, []).append({
            "setup": "edgar_offering",
            "direction": "long",
            "filed": fdate,
            "adsh": adsh,
            "form": form,
            "url": url,
            "why": f"filed {form} prospectus supplement (secondary/offering) on {fdate}",
        })
    return out


def _match_symbol(ciks: list[str], cik_to_sym: dict[int, str]) -> tuple[str, int] | None:
    for raw in ciks:
        if str(raw).isdigit() and (c := int(raw)) in cik_to_sym:
            return cik_to_sym[c], c
    return None


def fetch_recent(symbols: list[str], as_of: date, lookback_days: int = 2, form4_lookback_days: int = 3,
                 fetcher=_get, max_form4_fetch: int = MAX_FORM4_FETCH, *,
                 include_10b5_1: bool = False, include_sales: bool = False,
                 form4_single_min: float = FORM4_SINGLE_MIN, form4_cluster_min: float = FORM4_CLUSTER_MIN) -> dict:
    """Recent high-signal SEC EDGAR filings for `symbols`, keyed by symbol.

    Never raises on missing SEC_USER_AGENT or transient SEC outages: returns {"ok": False, "error": ..., "by_symbol": {}}
    so a screen can degrade cleanly to Door 2 + Yahoo earnings if EDGAR is unreachable.
    """
    start = as_of - timedelta(days=lookback_days)
    f4_start = as_of - timedelta(days=form4_lookback_days)
    try:
        t2c = ticker_ciks(fetcher)
    except Exception as e:  # noqa: BLE001
        log.warning("edgar_tickers_failed error=%r", e)
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200], "by_symbol": {}}

    cik_to_sym: dict[int, str] = {}
    for sym in symbols:
        c = t2c.get(sym) or t2c.get(sym.replace(".", "-")) or t2c.get(sym.replace(" ", "-"))
        if c is not None:
            cik_to_sym.setdefault(c, sym)

    by_symbol: dict[str, list[dict]] = {}
    counts = {
        "8k_material": 0, "8k_catalyst": 0, "8k_earnings": 0, "6k": 0,
        "13d": 0, "late": 0, "form4_buys": 0, "form4_10b5_1_skipped": 0,
    }
    truncated: list[str] = []
    seen_acc: set[tuple[str, str, str]] = set()

    def add(sym: str, event: dict) -> None:
        key = (sym, event["setup"], event.get("adsh") or event["url"])
        if key in seen_acc:
            return
        seen_acc.add(key)
        by_symbol.setdefault(sym, []).append(event)

    try:
        # 1. Material 8-Ks (Tier 1), move-gated catalyst 8-Ks (Tier 2), and earnings 8-Ks (Item 2.02)
        hits_8k, trunc_8k = _efts_hits("8-K", start, as_of, fetcher)
        if trunc_8k:
            truncated.append("8-K")
        for h in hits_8k:
            src = h.get("_source") or {}
            if src.get("sequence") != 1:
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            items = list(src.get("items") or [])
            adsh = src.get("adsh") or ""
            url = _doc_url(cik, h.get("_id") or "", adsh)
            fdate = src.get("file_date") or as_of.isoformat()
            mat = [i for i in items if i in MATERIAL_8K]
            if mat:
                desc = "; ".join(MATERIAL_8K[i] for i in mat)
                mat_dir = "long" if all(i in MATERIAL_8K_LONG for i in mat) else "short"
                add(sym, {"setup": "edgar_8k", "direction": mat_dir, "filed": fdate, "adsh": adsh, "items": mat,
                          "url": url, "why": f"filed {src.get('form', '8-K')} on {fdate}: {desc}"})
                counts["8k_material"] += 1
            if EARNINGS_ITEM in items:
                add(sym, {"setup": "edgar_earnings", "direction": "long", "filed": fdate, "adsh": adsh, "items": [EARNINGS_ITEM],
                          "url": url, "why": f"filed 8-K Item 2.02 (earnings release) on {fdate}"})
                counts["8k_earnings"] += 1
            cat = [i for i in items if i in LIVE_CATALYST_8K]
            if cat and not mat and EARNINGS_ITEM not in items:
                desc = "; ".join(LIVE_CATALYST_8K[i] for i in cat)
                add(sym, {"setup": "edgar_8k_catalyst", "direction": "long", "filed": fdate, "adsh": adsh, "items": cat,
                          "url": url, "why": f"filed {src.get('form', '8-K')} on {fdate}: {desc}"})
                counts["8k_catalyst"] += 1

        # 1b. Form 6-K (foreign private issuer reports — gated on a meaningful price move in screen.py)
        hits_6k, trunc_6k = _efts_hits("6-K", start, as_of, fetcher)
        if trunc_6k:
            truncated.append("6-K")
        for h in hits_6k:
            src = h.get("_source") or {}
            if src.get("sequence") != 1 or (src.get("form") or "").upper() != "6-K":
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            adsh = src.get("adsh") or ""
            url = _doc_url(cik, h.get("_id") or "", adsh)
            fdate = src.get("file_date") or as_of.isoformat()
            add(sym, {"setup": "edgar_6k", "direction": "long", "filed": fdate, "adsh": adsh, "url": url,
                      "why": f"filed Form 6-K on {fdate}"})
            counts["6k"] += 1

        # 2. Initial Schedule 13Ds and NT 10-K / NT 10-Q late-filing notices
        hits_other, trunc_other = _efts_hits("SC 13D,SCHEDULE 13D,NT 10-K,NT 10-Q", start, as_of, fetcher)
        if trunc_other:
            truncated.append("13D/NT")
        for h in hits_other:
            src = h.get("_source") or {}
            if src.get("sequence") != 1:
                continue
            form = (src.get("form") or "").upper()
            if form not in INITIAL_13D and form not in LATE_FORMS:
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            adsh = src.get("adsh") or ""
            url = _doc_url(cik, h.get("_id") or "", adsh)
            fdate = src.get("file_date") or as_of.isoformat()
            if form in INITIAL_13D:
                add(sym, {"setup": "edgar_13d", "direction": "long", "filed": fdate, "adsh": adsh, "url": url,
                          "why": f"filed initial activist Schedule 13D on {fdate}"})
                counts["13d"] += 1
            else:
                add(sym, {"setup": "edgar_late_filing", "direction": "short", "filed": fdate, "adsh": adsh, "url": url,
                          "why": f"filed {LATE_FORMS[form]} on {fdate}"})
                counts["late"] += 1

        # 3. Form 4 open-market insider purchases & concurrent sales (cached by accession number)
        f4_path = _cache_dir() / "form4.json"
        f4_cache = json.loads(f4_path.read_text()) if f4_path.exists() else {}
        fetched = 0
        f4_capped = 0
        buys_by_sym: dict[str, list[dict]] = {}
        sales_by_sym: dict[str, list[dict]] = {}
        hits_f4, trunc_f4 = _efts_hits("4", f4_start, as_of, fetcher)
        if trunc_f4:
            truncated.append("4")
        for h in hits_f4:
            src = h.get("_source") or {}
            if src.get("sequence") != 1 or (src.get("form") or "").upper() != "4":
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            adsh = src.get("adsh") or ""
            if not adsh:
                continue
            url = _doc_url(cik, h.get("_id") or "", adsh)
            if adsh not in f4_cache or f4_cache[adsh].get("_v") != FORM4_CACHE_VER:
                if fetched >= max_form4_fetch:
                    f4_capped += 1
                    continue
                try:
                    parsed = parse_form4(fetcher(url))
                    parsed["_cached"] = as_of.isoformat()
                    parsed["_v"] = FORM4_CACHE_VER
                    f4_cache[adsh] = parsed
                    fetched += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("edgar_form4_failed symbol=%s adsh=%s error=%r", sym, adsh, e)
                    continue
            parsed = f4_cache[adsh]
            insiders = [o for o in parsed.get("owners") or [] if o.get("officer") or o.get("director")]
            if not insiders:
                continue
            fdate = src.get("file_date") or as_of.isoformat()
            names = [o["name"] or o["title"] or "insider" for o in insiders]
            titles = [o["title"] for o in insiders if o.get("title")]
            is_csuite = bool(parsed.get("c_suite") or any(o.get("c_suite") for o in insiders))

            if parsed.get("buys"):
                disc_val = sum(b["value"] for b in parsed["buys"] if not b.get("rule_10b5_1"))
                plan_val = sum(b["value"] for b in parsed["buys"] if b.get("rule_10b5_1"))
                stake_pcts = [b["stake_increase_pct"] for b in parsed["buys"]
                              if b.get("stake_increase_pct") is not None and not b.get("rule_10b5_1")]
                if not stake_pcts:
                    stake_pcts = [b["stake_increase_pct"] for b in parsed["buys"] if b.get("stake_increase_pct") is not None]
                buys_by_sym.setdefault(sym, []).append({
                    "names": names,
                    "titles": titles,
                    "c_suite": is_csuite,
                    "value": disc_val + plan_val,
                    "disc_value": disc_val,
                    "plan_value": plan_val,
                    "rule_10b5_1": bool(disc_val <= 0 and (plan_val > 0 or parsed.get("rule_10b5_1"))),
                    "plan_adopted": parsed.get("plan_adopted"),
                    "stake_increase_pct": max(stake_pcts) if stake_pcts else None,
                    "new_position": any(b.get("new_position") for b in parsed["buys"]),
                    "filed": fdate,
                    "adsh": adsh,
                    "url": url,
                })
            if parsed.get("sales"):
                s_disc = sum(s["value"] for s in parsed["sales"] if not s.get("rule_10b5_1"))
                s_tot = sum(s["value"] for s in parsed["sales"])
                if s_tot > 0:
                    sales_by_sym.setdefault(sym, []).append({
                        "names": names,
                        "titles": titles,
                        "c_suite": is_csuite,
                        "value": s_tot,
                        "disc_value": s_disc,
                        "rule_10b5_1": s_disc <= 0,
                        "filed": fdate,
                        "adsh": adsh,
                        "url": url,
                    })
        if f4_capped:
            log.warning("edgar_form4_capped skipped=%d cap=%d", f4_capped, max_form4_fetch)
            truncated.append(f"4_xml({f4_capped})")
        cutoff = (as_of - timedelta(days=FORM4_CACHE_DAYS)).isoformat()
        pruned = {k: v for k, v in f4_cache.items() if not v.get("_cached") or v["_cached"] >= cutoff}
        if fetched or len(pruned) != len(f4_cache):
            storage.atomic_write_text(f4_path, json.dumps(pruned))

        for sym, rows in buys_by_sym.items():
            disc_rows = [r for r in rows if not r.get("rule_10b5_1") and r.get("disc_value", r["value"]) > 0]
            plan_rows = [r for r in rows if r.get("rule_10b5_1")]
            sym_sales = sales_by_sym.get(sym) or []
            sell_val = sum(s["value"] for s in sym_sales)
            sell_disc_val = sum(s["disc_value"] for s in sym_sales)

            if not disc_rows:
                counts["form4_10b5_1_skipped"] += 1
                if include_10b5_1 and plan_rows:
                    ptot = sum(r["value"] for r in plan_rows)
                    if ptot >= FORM4_CLUSTER_MIN:
                        plan_rows.sort(key=lambda r: -r["value"])
                        pwho = ", ".join(dict.fromkeys(r["names"][0] for r in plan_rows[:3]))
                        ad_txt = f" adopted {plan_rows[0]['plan_adopted']}" if plan_rows[0].get("plan_adopted") else ""
                        add(sym, {
                            "setup": "edgar_insider_10b5_1", "direction": "long",
                            "filed": max(r["filed"] for r in plan_rows), "adsh": plan_rows[0]["adsh"],
                            "url": plan_rows[0]["url"], "urls": [r["url"] for r in plan_rows[:3]],
                            "value": round(ptot), "insiders": len({n.upper() for r in plan_rows for n in r["names"]}),
                            "rule_10b5_1": True, "c_suite": any(r["c_suite"] for r in plan_rows),
                            "why": f"Form 4 scheduled 10b5-1 purchase{ad_txt} ({pwho}) totalling ${ptot:,.0f}",
                        })
                continue

            total_val = sum(r.get("disc_value", r["value"]) for r in disc_rows)
            distinct = {n.upper() for r in disc_rows for n in r["names"]}
            qualifies = total_val >= form4_single_min or (len(distinct) >= 2 and total_val >= form4_cluster_min)
            if not qualifies:
                continue
            # If insiders dumped more stock on the open market than they bought in the same window, skip live buy trigger.
            if sell_disc_val > total_val and not include_10b5_1:
                continue
            disc_rows.sort(key=lambda r: -r.get("disc_value", r["value"]))
            who = ", ".join(dict.fromkeys(r["names"][0] for r in disc_rows[:3]))
            cluster = f"cluster of {len(distinct)} insiders" if len(distinct) >= 2 else who
            c_suite = any(r.get("c_suite") for r in disc_rows)
            stake_vals = [r["stake_increase_pct"] for r in disc_rows if r.get("stake_increase_pct") is not None]
            max_stake = max(stake_vals) if stake_vals else None
            new_pos = any(r.get("new_position") for r in disc_rows)
            detail_bits = []
            if c_suite and len(distinct) == 1 and disc_rows[0].get("titles"):
                detail_bits.append(disc_rows[0]["titles"][0])
            elif c_suite:
                detail_bits.append("C-suite")
            if new_pos:
                detail_bits.append("new stake")
            elif max_stake is not None:
                detail_bits.append(f"+{max_stake * 100:.1f}% stake")
            if sell_val > 0:
                detail_bits.append(f"concurrent sales ${sell_val:,.0f}")
            detail_s = f"; {', '.join(detail_bits)}" if detail_bits else ""
            add(sym, {
                "setup": "edgar_insider_buy",
                "direction": "long",
                "filed": max(r["filed"] for r in disc_rows),
                "adsh": disc_rows[0]["adsh"],
                "url": disc_rows[0]["url"],
                "urls": [r["url"] for r in disc_rows[:3]],
                "value": round(total_val),
                "sell_value": round(sell_val),
                "net_value": round(total_val - sell_val),
                "insiders": len(distinct),
                "rule_10b5_1": False,
                "c_suite": c_suite,
                "stake_increase_pct": max_stake,
                "new_position": new_pos,
                "why": f"Form 4 discretionary buy ({cluster}{detail_s}) totalling ${total_val:,.0f} (latest filed {max(r['filed'] for r in disc_rows)})",
            })
            counts["form4_buys"] += 1

        if include_sales:
            for sym, srows in sales_by_sym.items():
                disc_s = [r for r in srows if not r.get("rule_10b5_1") and r.get("disc_value", 0) > 0]
                if not disc_s:
                    continue
                sval = sum(r["disc_value"] for r in disc_s)
                if sval < 500_000.0:
                    continue
                disc_s.sort(key=lambda r: -r["disc_value"])
                swho = ", ".join(dict.fromkeys(r["names"][0] for r in disc_s[:3]))
                add(sym, {
                    "setup": "edgar_insider_sale",
                    "direction": "short",
                    "filed": max(r["filed"] for r in disc_s),
                    "adsh": disc_s[0]["adsh"],
                    "url": disc_s[0]["url"],
                    "value": round(sval),
                    "insiders": len({n.upper() for r in disc_s for n in r["names"]}),
                    "rule_10b5_1": False,
                    "c_suite": any(r["c_suite"] for r in disc_s),
                    "why": f"Form 4 discretionary sale ({swho}) totalling ${sval:,.0f}",
                })
    except Exception as e:  # noqa: BLE001
        log.warning("edgar_fetch_failed error=%r", e)
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200], "by_symbol": by_symbol, "counts": counts}

    return {
        "ok": True,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window": [start.isoformat(), as_of.isoformat()],
        "matched_ciks": len(cik_to_sym),
        "counts": counts,
        "truncated": truncated,
        "by_symbol": by_symbol,
    }


class _HTMLText(HTMLParser):
    """Strip HTML/iXBRL tags into clean readable paragraphs without external dependencies."""

    SKIP = {"script", "style", "head", "title", "ix:header", "ix:hidden", "noscript"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    BREAK = {"p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr", "section", "article"}
    CELL = {"td", "th"}

    def __init__(self):
        super().__init__()
        self._skip_stack: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if self._skip_stack:
            if t not in self.VOID:
                self._skip_stack.append(t)
            return
        if t in self.SKIP or any(k.lower() == "style" and "display:none" in (v or "").replace(" ", "").lower() for k, v in attrs):
            if t not in self.VOID:
                self._skip_stack.append(t)
            return
        if t in self.BREAK:
            self.parts.append("\n")
        elif t in self.CELL:
            self.parts.append(" | ")

    def handle_startendtag(self, tag, attrs):
        t = tag.lower()
        if self._skip_stack:
            return
        if t in self.BREAK:
            self.parts.append("\n")
        elif t in self.CELL:
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        t = tag.lower()
        if self._skip_stack:
            for i in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[i] == t:
                    del self._skip_stack[i:]
                    break
            return
        if t in self.BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_stack:
            self.parts.append(data)


def html_to_text(raw: bytes | str, max_chars: int = 8_000, trim_boilerplate: bool = True) -> str:
    """Convert raw SEC HTML or plain text into concise, readable Markdown-friendly text."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    if "<html" in text[:4000].lower() or "<p" in text[:4000].lower() or "<div" in text[:4000].lower() or "<table" in text[:4000].lower():
        parser = _HTMLText()
        parser.feed(text)
        text = "".join(parser.parts)
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line.replace("\xa0", " ")).strip(" |")
        line = re.sub(r"(?:\s*\|\s*){2,}", " | ", line)
        if not line:
            continue
        if trim_boilerplate and sum(len(x) + 1 for x in lines) >= 3_000 and BOILERPLATE_STOP.match(line):
            break
        lines.append(line)
        if sum(len(x) + 1 for x in lines) >= max_chars + 400:
            break
    out = "\n".join(lines)
    if len(out) > max_chars:
        cut = out.rfind("\n", 0, max_chars)
        out = out[:cut if cut > max_chars // 2 else max_chars].rstrip() + "\n[... trimmed for brevity ...]"
    return out


def read_url(url: str, max_chars: int = 14_000, fetcher=_get) -> str:
    """Fetch a sec.gov filing URL using SEC_USER_AGENT and return clean readable text."""
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    if parsed.scheme != "https" or host not in SEC_HOSTS:
        raise ValueError(f"fr edgar read only fetches https://sec.gov URLs (got {url!r})")
    raw = fetcher(url.strip())
    return html_to_text(raw, max_chars=max_chars, trim_boilerplate=False)


def company_submissions(cik: int, fetcher=_get) -> dict:
    """Per-company recent SEC filings metadata, cached for SUBMISSIONS_TTL seconds."""
    path = _cache_dir() / "submissions" / f"CIK{cik:010d}.json"
    if path.exists() and time.time() - path.stat().st_mtime < SUBMISSIONS_TTL:
        return json.loads(path.read_text())
    data = json.loads(fetcher(SUBMISSIONS_URL.format(cik=cik)))
    storage.atomic_write_text(path, json.dumps(data))
    return data


def _pick_exhibit(cik: int, acc: str, primary_doc: str, form: str, fetcher=_get) -> tuple[str, str]:
    """For 8-K / 6-K filings, prefer Exhibit 99.1 (the actual press release) over the 1-page cover sheet."""
    acc_no = acc.replace("-", "")
    default = (primary_doc, ARCHIVE_URL.format(cik=cik, acc=acc_no, doc=primary_doc))
    if not form.upper().startswith(("8-K", "6-K")):
        return default
    try:
        idx = json.loads(fetcher(INDEX_URL.format(cik=cik, acc=acc_no)))
    except Exception:  # noqa: BLE001
        return default
    items = ((idx.get("directory") or {}).get("item")) or []
    candidates = []
    for it in items:
        name = str(it.get("name") or "")
        low = name.lower()
        if not low.endswith((".htm", ".html", ".txt")) or name == primary_doc or XBRL_TABLE_RE.search(name):
            continue
        if low.endswith(".txt") and acc_no in low.replace("-", ""):
            continue  # skip the raw full-submission .txt bundle
        try:
            size = int(it.get("size") or 0)
        except ValueError:
            size = 0
        if size < 400:
            continue
        score = (2 if EX99_RE.search(name) else 0) + (1 if low.endswith((".htm", ".html")) else 0)
        candidates.append((score, size, name))
    if not candidates:
        return default
    candidates.sort(reverse=True)
    best = candidates[0][2]
    if candidates[0][0] >= 2:
        return best, ARCHIVE_URL.format(cik=cik, acc=acc_no, doc=best)
    return default


def _cached_doc_text(cik: int, acc: str, doc: str, url: str, max_chars: int, fetcher=_get) -> str:
    acc_no = acc.replace("-", "")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", doc)
    path = _cache_dir() / "docs" / f"{acc_no}_{safe}.txt"
    text = path.read_text() if path.exists() else ""
    if not text.strip():
        text = html_to_text(fetcher(url), max_chars=12_000, trim_boilerplate=True)
        if text.strip():
            storage.atomic_write_text(path, text)
    if len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars)
        return text[:cut if cut > max_chars // 2 else max_chars].rstrip() + "\n[... trimmed for brevity ...]"
    return text


def recent_filings_text(symbol: str, cik: int, as_of: date, *, earnings_days: int = 45, material_days: int = 21,
                        max_filings: int = 3, primary_chars: int = 6_000, secondary_chars: int = 2_600,
                        fetcher=_get) -> list[dict]:
    """Recent primary SEC filing text (preferring Exhibit 99.1 press releases) for one company."""
    try:
        sub = company_submissions(cik, fetcher=fetcher)
    except Exception as e:  # noqa: BLE001
        log.warning("edgar_submissions_failed symbol=%s cik=%s error=%r", symbol, cik, e)
        return []
    rec = (sub.get("filings") or {}).get("recent") or {}
    forms = rec.get("form") or []
    dates = rec.get("filingDate") or []
    accs = rec.get("accessionNumber") or []
    docs = rec.get("primaryDocument") or []
    items_col = rec.get("items") or []

    earn_cut = (as_of - timedelta(days=earnings_days)).isoformat()
    mat_cut = (as_of - timedelta(days=material_days)).isoformat()
    recent_cut = (as_of - timedelta(days=7)).isoformat()

    picked: list[dict] = []
    have_earnings = False
    for i, form in enumerate(forms):
        fdate = dates[i] if i < len(dates) else ""
        if not fdate or fdate < earn_cut:
            break
        fu = str(form).upper()
        acc = accs[i] if i < len(accs) else ""
        pdoc = docs[i] if i < len(docs) else ""
        raw_items = items_col[i] if i < len(items_col) else []
        items = raw_items if isinstance(raw_items, list) else [x.strip() for x in str(raw_items).split(",") if x.strip()]
        if not acc or not pdoc:
            continue
        is_earn_8k = fu in ("8-K", "8-K/A") and EARNINGS_ITEM in items
        is_mat_8k = fu in ("8-K", "8-K/A") and any(x in MATERIAL_8K for x in items)
        is_cat_8k = fu in ("8-K", "8-K/A") and any(x in CATALYST_8K for x in items)
        is_recent_8k = fu == "8-K" and fdate >= recent_cut
        is_6k = fu in ("6-K", "6-K/A") and fdate >= mat_cut
        is_13d_or_late = fu in INITIAL_13D or fu in LATE_FORMS
        if is_earn_8k and not have_earnings:
            picked.append({"form": fu, "filed": fdate, "acc": acc, "primary_doc": pdoc, "items": items, "kind": "earnings"})
            have_earnings = True
        elif fdate >= mat_cut and (is_mat_8k or is_13d_or_late or is_cat_8k or is_recent_8k or is_6k):
            picked.append({"form": fu, "filed": fdate, "acc": acc, "primary_doc": pdoc, "items": items,
                           "kind": "earnings" if (is_6k and not have_earnings) else "material"})
            if is_6k and not have_earnings:
                have_earnings = True
        if len(picked) >= max_filings:
            break

    out: list[dict] = []
    for idx, row in enumerate(picked):
        doc, url = _pick_exhibit(cik, row["acc"], row["primary_doc"], row["form"], fetcher=fetcher)
        limit = primary_chars if (idx == 0 or row["kind"] == "earnings") else secondary_chars
        try:
            body = _cached_doc_text(cik, row["acc"], doc, url, max_chars=limit, fetcher=fetcher)
        except Exception as e:  # noqa: BLE001
            log.warning("edgar_doc_failed symbol=%s url=%s error=%r", symbol, url, e)
            continue
        if not body.strip():
            continue
        out.append({
            "form": row["form"],
            "filed": row["filed"],
            "items": row["items"],
            "doc": doc,
            "url": url,
            "text": body,
        })
    return out


# ---- Historical Backfill & Quantitative Event Study ---------------------------------------------------------

def backfill(start: date, end: date, *, symbols: list[str] | None = None, chunk_days: int = 7,
             include_form4: bool = True, max_form4_per_chunk: int = 250,
             out_path: Path | None = None, fetcher=_get, on_chunk=None) -> dict:
    """Backfill historical SEC EDGAR events across `(start, end)` in chunks for quantitative event studies.

    Stores every matched 8-K (Tier 1 material, Tier 2 catalyst, 2.02 earnings), 6-K, 13D, NT 10-K/Q, and
    Form 4 (discretionary buys, 10b5-1 buys, and discretionary sales) into `data/edgar/backfill/<start>_<end>.json`.
    Uses a permanent Form 4 XML cache (`data/edgar/form4_archive.json`) so extending or re-running is fast.
    """
    if start > end:
        raise ValueError(f"start ({start}) must be <= end ({end})")
    if symbols is None:
        from .universe import ETFS, screen_universe
        symbols = [s for s in screen_universe() if s not in ETFS]

    t2c = ticker_ciks(fetcher)
    cik_to_sym: dict[int, str] = {}
    for sym in symbols:
        c = t2c.get(sym) or t2c.get(sym.replace(".", "-")) or t2c.get(sym.replace(" ", "-"))
        if c is not None:
            cik_to_sym.setdefault(c, sym)

    f4_arch_path = _cache_dir() / "form4_archive.json"
    f4_cache = json.loads(f4_arch_path.read_text()) if f4_arch_path.exists() else {}

    events: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    truncated_chunks: list[str] = []
    total_f4_fetched = 0

    def _emit(ev: dict) -> None:
        key = (ev["symbol"], ev["setup"], ev.get("adsh") or f"{ev['filed']}:{ev.get('url', '')}")
        if key not in seen:
            seen.add(key)
            events.append(ev)

    cur = start
    chunks = 0
    while cur <= end:
        chunk_end = min(end, cur + timedelta(days=max(1, chunk_days) - 1))
        chunks += 1
        chunk_new = 0
        f4_fetched_here = 0

        # 1. 8-Ks
        hits_8k, tr_8k = _efts_hits("8-K", cur, chunk_end, fetcher)
        if tr_8k:
            truncated_chunks.append(f"8-K:{cur}..{chunk_end}")
        for h in hits_8k:
            src = h.get("_source") or {}
            if src.get("sequence") != 1:
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            items = list(src.get("items") or [])
            adsh = src.get("adsh") or ""
            url = _doc_url(cik, h.get("_id") or "", adsh)
            fdate = src.get("file_date") or cur.isoformat()
            mat = [i for i in items if i in MATERIAL_8K]
            if mat:
                mat_dir = "long" if all(i in MATERIAL_8K_LONG for i in mat) else "short"
                _emit({"symbol": sym, "setup": "edgar_8k", "direction": mat_dir, "filed": fdate,
                       "adsh": adsh, "items": mat, "url": url})
                chunk_new += 1
            if EARNINGS_ITEM in items:
                _emit({"symbol": sym, "setup": "edgar_earnings", "direction": "long", "filed": fdate,
                       "adsh": adsh, "items": [EARNINGS_ITEM], "url": url})
                chunk_new += 1
            cat = [i for i in items if i in CATALYST_8K]
            if cat and not mat and EARNINGS_ITEM not in items:
                _emit({"symbol": sym, "setup": "edgar_8k_catalyst", "direction": "move", "filed": fdate,
                       "adsh": adsh, "items": cat, "url": url})
                chunk_new += 1

        # 2. 6-Ks
        hits_6k, tr_6k = _efts_hits("6-K", cur, chunk_end, fetcher)
        if tr_6k:
            truncated_chunks.append(f"6-K:{cur}..{chunk_end}")
        for h in hits_6k:
            src = h.get("_source") or {}
            if src.get("sequence") != 1 or (src.get("form") or "").upper() != "6-K":
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            adsh = src.get("adsh") or ""
            _emit({"symbol": sym, "setup": "edgar_6k", "direction": "move",
                   "filed": src.get("file_date") or cur.isoformat(), "adsh": adsh,
                   "items": [], "url": _doc_url(cik, h.get("_id") or "", adsh)})
            chunk_new += 1

        # 3. 13D & NT 10-K/Q
        hits_oth, tr_oth = _efts_hits("SC 13D,SCHEDULE 13D,NT 10-K,NT 10-Q", cur, chunk_end, fetcher)
        if tr_oth:
            truncated_chunks.append(f"13D/NT:{cur}..{chunk_end}")
        for h in hits_oth:
            src = h.get("_source") or {}
            if src.get("sequence") != 1:
                continue
            form = (src.get("form") or "").upper()
            if form not in INITIAL_13D and form not in LATE_FORMS:
                continue
            hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
            if not hit:
                continue
            sym, cik = hit
            adsh = src.get("adsh") or ""
            is_13d = form in INITIAL_13D
            _emit({"symbol": sym, "setup": "edgar_13d" if is_13d else "edgar_late_filing",
                   "direction": "long" if is_13d else "short",
                   "filed": src.get("file_date") or cur.isoformat(), "adsh": adsh,
                   "items": [form], "url": _doc_url(cik, h.get("_id") or "", adsh)})
            chunk_new += 1

        # 4. Form 4 (optional; permanent XML cache)
        if include_form4:
            hits_f4, tr_f4 = _efts_hits("4", cur, chunk_end, fetcher)
            if tr_f4:
                truncated_chunks.append(f"4:{cur}..{chunk_end}")
            buys_by_day_sym: dict[tuple[str, str], list[dict]] = {}
            sales_by_day_sym: dict[tuple[str, str], list[dict]] = {}
            for h in hits_f4:
                src = h.get("_source") or {}
                if src.get("sequence") != 1 or (src.get("form") or "").upper() != "4":
                    continue
                hit = _match_symbol(src.get("ciks") or [], cik_to_sym)
                if not hit:
                    continue
                sym, cik = hit
                adsh = src.get("adsh") or ""
                if not adsh:
                    continue
                url = _doc_url(cik, h.get("_id") or "", adsh)
                if adsh not in f4_cache or f4_cache[adsh].get("_v") != FORM4_CACHE_VER:
                    if f4_fetched_here >= max_form4_per_chunk:
                        continue
                    try:
                        parsed = parse_form4(fetcher(url))
                        parsed["_v"] = FORM4_CACHE_VER
                        f4_cache[adsh] = parsed
                        f4_fetched_here += 1
                        total_f4_fetched += 1
                    except Exception:  # noqa: BLE001
                        continue
                parsed = f4_cache[adsh]
                insiders = [o for o in parsed.get("owners") or [] if o.get("officer") or o.get("director")]
                if not insiders:
                    continue
                fdate = src.get("file_date") or cur.isoformat()
                names = [o["name"] or o["title"] or "insider" for o in insiders]
                c_suite = bool(parsed.get("c_suite") or any(o.get("c_suite") for o in insiders))
                if parsed.get("buys"):
                    dval = sum(b["value"] for b in parsed["buys"] if not b.get("rule_10b5_1"))
                    pval = sum(b["value"] for b in parsed["buys"] if b.get("rule_10b5_1"))
                    spcts = [b["stake_increase_pct"] for b in parsed["buys"] if b.get("stake_increase_pct") is not None]
                    buys_by_day_sym.setdefault((fdate, sym), []).append({
                        "names": names, "c_suite": c_suite, "value": dval + pval, "disc_value": dval,
                        "rule_10b5_1": dval <= 0 and pval > 0, "stake_increase_pct": max(spcts) if spcts else None,
                        "new_position": any(b.get("new_position") for b in parsed["buys"]),
                        "adsh": adsh, "url": url,
                    })
                if parsed.get("sales"):
                    sdval = sum(s["value"] for s in parsed["sales"] if not s.get("rule_10b5_1"))
                    if sdval >= 500_000.0:
                        sales_by_day_sym.setdefault((fdate, sym), []).append({
                            "names": names, "c_suite": c_suite, "value": sdval, "adsh": adsh, "url": url,
                        })
            for (fdate, sym), rows in buys_by_day_sym.items():
                disc = [r for r in rows if not r["rule_10b5_1"] and r["disc_value"] > 0]
                plan = [r for r in rows if r["rule_10b5_1"]]
                if disc:
                    tval = sum(r["disc_value"] for r in disc)
                    n_ins = len({n.upper() for r in disc for n in r["names"]})
                    if tval >= FORM4_SINGLE_MIN or (n_ins >= 2 and tval >= FORM4_CLUSTER_MIN):
                        spcts = [r["stake_increase_pct"] for r in disc if r.get("stake_increase_pct") is not None]
                        _emit({
                            "symbol": sym, "setup": "edgar_insider_buy", "direction": "long", "filed": fdate,
                            "adsh": disc[0]["adsh"], "items": ["F4_DISC_BUY"], "url": disc[0]["url"],
                            "value": round(tval), "insiders": n_ins, "rule_10b5_1": False,
                            "c_suite": any(r["c_suite"] for r in disc),
                            "stake_increase_pct": max(spcts) if spcts else None,
                            "new_position": any(r["new_position"] for r in disc),
                        })
                        chunk_new += 1
                elif plan:
                    ptot = sum(r["value"] for r in plan)
                    if ptot >= FORM4_CLUSTER_MIN:
                        _emit({
                            "symbol": sym, "setup": "edgar_insider_10b5_1", "direction": "long", "filed": fdate,
                            "adsh": plan[0]["adsh"], "items": ["F4_10B5_1_BUY"], "url": plan[0]["url"],
                            "value": round(ptot), "insiders": len({n.upper() for r in plan for n in r["names"]}),
                            "rule_10b5_1": True, "c_suite": any(r["c_suite"] for r in plan),
                        })
                        chunk_new += 1
            for (fdate, sym), srows in sales_by_day_sym.items():
                sval = sum(r["value"] for r in srows)
                _emit({
                    "symbol": sym, "setup": "edgar_insider_sale", "direction": "short", "filed": fdate,
                    "adsh": srows[0]["adsh"], "items": ["F4_DISC_SALE"], "url": srows[0]["url"],
                    "value": round(sval), "insiders": len({n.upper() for r in srows for n in r["names"]}),
                    "rule_10b5_1": False, "c_suite": any(r["c_suite"] for r in srows),
                })
                chunk_new += 1
            if f4_fetched_here:
                storage.atomic_write_text(f4_arch_path, json.dumps(f4_cache))

        if on_chunk:
            on_chunk(cur, chunk_end, chunk_new, f4_fetched_here)
        cur = chunk_end + timedelta(days=1)

    events.sort(key=lambda e: (e["filed"], e["symbol"], e["setup"]))
    dest = out_path or (_cache_dir() / "backfill" / f"{start.isoformat()}_{end.isoformat()}.json")
    payload = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "universe_matched": len(cik_to_sym),
        "chunks": chunks,
        "form4_xml_fetched": total_f4_fetched,
        "truncated": truncated_chunks,
        "count": len(events),
        "events": events,
    }
    storage.atomic_write_text(dest, json.dumps(payload, indent=1) + "\n")
    return {**payload, "path": str(dest)}


def study(backfill_path: Path | None = None, *, bars_df=None, out_dir: Path | None = None) -> dict:
    """Quantitative event study of backfilled SEC EDGAR filings vs. forward 1d/3d/5d/10d SPY-hedged returns.

    Strict zero-lookahead alignment: entry is the close of the first trading session `t0 >= filed`;
    move-gated catalysts check `|ret_day0| >= 1.0 ATR` on `t0` and follow `sign(ret_day0)` from `t0` onward.
    """
    import numpy as np
    import pandas as pd
    from . import bars
    from .analytics.technicals import atr

    if backfill_path is None:
        bdir = _cache_dir() / "backfill"
        files = sorted(bdir.glob("*.json")) if bdir.exists() else []
        if not files:
            raise FileNotFoundError(f"no EDGAR backfill files under {bdir}; run `fr edgar backfill` first")
        backfill_path = files[-1]
    doc = json.loads(Path(backfill_path).read_text())
    events = doc.get("events") or []
    if not events:
        raise ValueError(f"backfill file has 0 events: {backfill_path}")

    syms = sorted({e["symbol"] for e in events} | {"SPY"})
    px = bars_df if bars_df is not None else bars.load(syms)
    if px.empty or "SPY" not in set(px["symbol"].unique()):
        raise ValueError("daily bars missing SPY or empty; run `fr bars` first")

    # Pre-index daily closes & ATR% per symbol for fast O(log N) lookup
    by_sym: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for sym, df in px.groupby("symbol"):
        s = df.sort_values("date").reset_index(drop=True)
        dts = pd.to_datetime(s["date"]).dt.strftime("%Y-%m-%d").to_numpy()
        cls = s["close"].to_numpy(float)
        if len(s) >= 20:
            atrp = (atr(s).to_numpy() / np.where(cls > 0, cls, np.nan))
        else:
            atrp = np.full(len(s), np.nan)
        by_sym[str(sym)] = (dts, cls, atrp)

    spy_dts, spy_cls, _ = by_sym["SPY"]
    spy_idx = {d: i for i, d in enumerate(spy_dts)}

    scored: list[dict] = []
    for ev in events:
        sym = ev["symbol"]
        if sym not in by_sym:
            continue
        dts, cls, atrp = by_sym[sym]
        pos = int(np.searchsorted(dts, ev["filed"], side="left"))
        if pos <= 0 or pos >= len(dts) - 1:
            continue
        d0 = str(dts[pos])
        si = spy_idx.get(d0)
        if si is None or si <= 0:
            continue
        ret0 = cls[pos] / cls[pos - 1] - 1.0
        spy0 = spy_cls[si] / spy_cls[si - 1] - 1.0
        resid0 = ret0 - spy0
        a0 = float(atrp[pos - 1]) if not np.isnan(atrp[pos - 1]) and atrp[pos - 1] > 0 else None
        move_atr = (resid0 / a0) if a0 else None
        moved = bool(move_atr is not None and (abs(move_atr) >= 1.0 or abs(resid0) >= 0.03))

        dir_raw = ev.get("direction", "long")
        if dir_raw == "move":
            sign = 1.0 if resid0 >= 0 else -1.0
        else:
            sign = 1.0 if dir_raw == "long" else -1.0

        fwd: dict[str, float | None] = {}
        for h in (1, 3, 5, 10):
            if pos + h < len(dts) and si + h < len(spy_cls):
                r_s = cls[pos + h] / cls[pos] - 1.0
                r_m = spy_cls[si + h] / spy_cls[si] - 1.0
                fwd[f"d{h}"] = round(sign * (r_s - r_m) * 10_000.0, 1)
            else:
                fwd[f"d{h}"] = None
        scored.append({
            **ev, "trade_date": d0, "ret0_bp": round(ret0 * 10_000, 1),
            "resid0_bp": round(resid0 * 10_000, 1),
            "move_atr": round(move_atr, 2) if move_atr is not None else None,
            "moved": moved, "sign": int(sign), **fwd,
        })

    def _agg(label: str, rows: list[dict]) -> dict | None:
        r5 = [r["d5"] for r in rows if r.get("d5") is not None]
        if not r5:
            return None
        r1 = [r["d1"] for r in rows if r.get("d1") is not None]
        r3 = [r["d3"] for r in rows if r.get("d3") is not None]
        r10 = [r["d10"] for r in rows if r.get("d10") is not None]
        sd5 = math.sqrt(sum((x - mean(r5)) ** 2 for x in r5) / (len(r5) - 1)) if len(r5) >= 3 else None
        t5 = round(mean(r5) / (sd5 / math.sqrt(len(r5))), 2) if sd5 and sd5 > 0 else None
        return {
            "bucket": label,
            "n": len(r5),
            "d1_bp": round(mean(r1), 1) if r1 else None,
            "d3_bp": round(mean(r3), 1) if r3 else None,
            "d5_bp": round(mean(r5), 1),
            "d5_med_bp": round(median(r5), 1),
            "d5_win": round(sum(x > 0 for x in r5) / len(r5), 3),
            "d5_t": t5,
            "d10_bp": round(mean(r10), 1) if r10 else None,
        }

    buckets_spec: list[tuple[str, list[dict]]] = [
        ("Form 4: discretionary buy (ALL)", [r for r in scored if r["setup"] == "edgar_insider_buy"]),
        ("Form 4: 10b5-1 autopilot buy", [r for r in scored if r["setup"] == "edgar_insider_10b5_1"]),
        ("Form 4: cluster buy (2+ insiders)", [r for r in scored if r["setup"] == "edgar_insider_buy" and (r.get("insiders") or 0) >= 2]),
        ("Form 4: C-suite discretionary buy", [r for r in scored if r["setup"] == "edgar_insider_buy" and r.get("c_suite")]),
        ("Form 4: high stake add (>=10% or new)", [r for r in scored if r["setup"] == "edgar_insider_buy" and (r.get("new_position") or (r.get("stake_increase_pct") or 0) >= 0.10)]),
        ("Form 4: tiny stake add (<5%)", [r for r in scored if r["setup"] == "edgar_insider_buy" and not r.get("new_position") and r.get("stake_increase_pct") is not None and r["stake_increase_pct"] < 0.05]),
        ("Form 4: discretionary sale ($500k+, short)", [r for r in scored if r["setup"] == "edgar_insider_sale"]),
        ("8-K Tier 1: material distress/control (ALL)", [r for r in scored if r["setup"] == "edgar_8k"]),
    ]
    for code in sorted(MATERIAL_8K):
        buckets_spec.append((f"8-K {code} ({MATERIAL_8K[code].split(' (')[0]})",
                             [r for r in scored if r["setup"] == "edgar_8k" and code in (r.get("items") or [])]))
    buckets_spec.append(("8-K Tier 2: catalyst (move-gated >=1 ATR)",
                         [r for r in scored if r["setup"] == "edgar_8k_catalyst" and r["moved"]]))
    for code in sorted(CATALYST_8K):
        buckets_spec.append((f"8-K {code} move-gated (>=1 ATR)",
                             [r for r in scored if r["setup"] == "edgar_8k_catalyst" and r["moved"] and code in (r.get("items") or [])]))
    buckets_spec += [
        ("8-K 2.02 earnings (move-gated >=1 ATR, follow)", [r for r in scored if r["setup"] == "edgar_earnings" and r["moved"]]),
        ("Schedule 13D (activist, long)", [r for r in scored if r["setup"] == "edgar_13d"]),
        ("NT 10-K/Q (late filing, short)", [r for r in scored if r["setup"] == "edgar_late_filing"]),
        ("Form 6-K (move-gated >=1 ATR, follow)", [r for r in scored if r["setup"] == "edgar_6k" and r["moved"]]),
    ]
    # Note: for 8-K 2.02 move-gated follow, re-sign by day-0 direction cleanly
    for label, rows in buckets_spec:
        if "2.02 earnings" in label:
            for r in rows:
                if r["resid0_bp"] < 0:
                    for k in ("d1", "d3", "d5", "d10"):
                        if r.get(k) is not None:
                            r[k] = -r[k]

    summary = [agg for label, rows in buckets_spec if (agg := _agg(label, rows)) is not None]
    result = {
        "source": str(backfill_path),
        "window": [doc.get("start"), doc.get("end")],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "events_total": len(events),
        "events_scored": len(scored),
        "buckets": summary,
    }
    dest_dir = out_dir or _cache_dir()
    storage.atomic_write_text(dest_dir / "study.json", json.dumps(result, indent=1) + "\n")
    storage.atomic_write_text(dest_dir / "STUDY.md", format_study_md(result))
    return result


def format_study_md(res: dict) -> str:
    """Clean Markdown summary of `edgar.study()` forward hedged returns by filing type."""
    def _bp(v) -> str:
        return f"{v:+.1f}" if isinstance(v, (int, float)) else "—"

    lines = [
        "# SEC EDGAR Filing Event Study (Forward SPY-Hedged Returns)",
        "",
        f"- **Window:** `{res['window'][0]}` → `{res['window'][1]}` | **Scored events:** `{res['events_scored']:,}` / `{res['events_total']:,}`",
        "- **Alignment:** Zero-lookahead entry at filing-day close (`t0`); returns are signed SPY-hedged bps (`d1`, `d3`, `d5`, `d10`).",
        "",
        "| Signal Bucket | N | 1d bp | 3d bp | 5d bp | 5d Med | 5d Win | 5d t | 10d bp |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for b in res["buckets"]:
        t_s = f"{b['d5_t']:+.2f}" if b.get("d5_t") is not None else "—"
        lines.append(
            f"| {b['bucket']} | {b['n']} | {_bp(b['d1_bp'])} | {_bp(b['d3_bp'])} | **{_bp(b['d5_bp'])}** | "
            f"{_bp(b['d5_med_bp'])} | {b['d5_win']*100:.0f}% | {t_s} | {_bp(b['d10_bp'])} |"
        )
    return "\n".join(lines) + "\n"
