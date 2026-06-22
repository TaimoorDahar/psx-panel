"""
PSX company-page and feed scraper (Phase 4).

Provides:
  scrape_company(symbol)        → fundamentals + 3-tab announcements with doc_ids
  scrape_feed_companies(count)  → POST /announcements market-wide feed
  scrape_feed_psx(count)        → POST /announcements PSX notices
  refresh_pdf_texts()           → download + extract PDFs for pending announcements

Compliance constraints (hard limits):
  - ≥ 2.5 s between PSX requests (RATE_LIMIT_SECS)
  - Cache aggressively: never re-download a PDF already on disk; daily company scrape
  - User-Agent identifies this tool and provides contact
  - Personal/decision-support use only. Not for commercial redistribution.
    PSX data license: marketdatarequest@psx.com.pk
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytz

import database as db
import parsing

log = logging.getLogger("psx.scraper")

PKT  = pytz.timezone("Asia/Karachi")
BASE = "https://dps.psx.com.pk"

# Identifies this tool to PSX; lets them contact us if needed
_UA = (
    "PSX-Panel/1.0 (personal investment dashboard; "
    "contact: rajahumayun453@gmail.com) httpx/0.27"
)
HEADERS = {
    "User-Agent": _UA,
    "Accept":     "text/html,application/xhtml+xml,*/*;q=0.8",
    "Referer":    BASE,
}
FEED_HEADERS = {**HEADERS, "X-Requested-With": "XMLHttpRequest"}

# Minimum gap between ANY PSX request (seconds)
RATE_LIMIT_SECS: float = 2.5

# PDF files cached by doc_id; text capped to avoid bloating the DB
PDF_CACHE_DIR  = Path(__file__).parent / "pdf_cache"
PDF_MAX_CHARS  = 20_000

# Rescrape company page no more than once every 23 h
COMPANY_STALE_SECS = 23 * 3600

_client      = httpx.Client(headers=HEADERS, timeout=25, follow_redirects=True)
_last_req_ts: float = 0.0


# ── Rate limiter ──────────────────────────────────────────────────────────────

def _get(url: str, **kw) -> httpx.Response:
    _throttle()
    log.debug("GET %s", url)
    r = _client.get(url, **kw)
    r.raise_for_status()
    return r


def _post(url: str, data: dict, **kw) -> httpx.Response:
    _throttle()
    log.debug("POST %s %s", url, data)
    r = _client.post(url, data=data, headers=FEED_HEADERS, **kw)
    r.raise_for_status()
    return r


def _throttle():
    global _last_req_ts
    elapsed = time.time() - _last_req_ts
    if elapsed < RATE_LIMIT_SECS:
        time.sleep(RATE_LIMIT_SECS - elapsed)
    _last_req_ts = time.time()


# ── Announcement type classification ──────────────────────────────────────────

def _classify_ann(title: str, tab_type: str = "other") -> str:
    """
    Classify announcement type by combining tab position hint with title keywords.
    Keywords take precedence over the tab hint for dividend/bonus/right distinctions.
    """
    t = title.lower()
    if "board meeting" in t:
        return "board_meeting"
    if tab_type == "board_meeting":
        return "board_meeting"
    if any(x in t for x in ["cash dividend", "interim dividend", "final dividend",
                             "credit of dividend", "payment of dividend"]):
        return "dividend"
    if "bonus" in t and "dividend" not in t:
        return "bonus"
    if "right" in t and ("issue" in t or "subscription" in t or "entitlement" in t):
        return "right"
    if tab_type == "result":
        return "result"
    if any(x in t for x in ["financial result", "quarterly report", "annual report",
                             "half year", "transmission of", "half-year", "results"]):
        return "result"
    return tab_type if tab_type in ("result", "board_meeting", "other") else "other"


def _parse_ann_date_ts(date_str: str) -> int:
    """Parse 'Apr 29, 2026' or 'Jun 12, 2026' → midnight PKT unix timestamp."""
    from datetime import datetime as _dt
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            naive = _dt.strptime(date_str.strip(), fmt)
            return int(PKT.localize(naive.replace(hour=0, minute=0, second=0)).timestamp())
        except ValueError:
            continue
    log.warning("Could not parse announcement date: %r", date_str)
    return int(datetime.now(PKT).replace(hour=0, minute=0, second=0).timestamp())


# ── Company page scraper ───────────────────────────────────────────────────────

def scrape_company(symbol: str) -> dict:
    """
    Fetch /company/{symbol}, parse and store:
      - fundamentals: market_cap, shares, free_float, EPS (from annual table)
      - announcements: all 3 tabs with doc_id + pdf_url

    Returns {"fundamentals": {...}, "announcements": [...], "symbol": symbol}.
    Returns {"error": ...} on network failure; cached DB data is NOT overwritten.
    """
    symbol = symbol.upper().strip()
    ts_now = int(time.time())

    try:
        r = _get(f"{BASE}/company/{symbol}")
    except Exception as e:
        log.error("scrape_company(%s): %s", symbol, e)
        return {"symbol": symbol, "error": str(e)}

    html = r.text

    # ── Profile stats ──────────────────────────────────────────────────────────
    profile = parsing.parse_company_profile(html)
    market_cap_thousands = profile.get("market_cap_thousands")
    market_cap_pkr_mn    = (
        round(market_cap_thousands / 1_000, 2) if market_cap_thousands else None
    )

    # EPS from annual financials table
    eps = parsing.parse_company_annual_eps(html)

    fund_record = {
        "market_cap_pkr_mn":  market_cap_pkr_mn,
        "eps":                eps,
        "shares_outstanding": profile.get("shares_outstanding"),
        "free_float_pct":     profile.get("free_float_pct"),
        "company_fetched_at": ts_now,
    }

    # ── Announcements from 3 tabs ──────────────────────────────────────────────
    raw_anns  = parsing.parse_company_announcement_tabs(html)
    ann_count = 0
    ann_records = []
    for row in raw_anns:
        ann_type = _classify_ann(row["title"], row.get("tab_type", "other"))
        date_ts  = _parse_ann_date_ts(row["date"])
        ann = {
            "symbol":   symbol,
            "date_ts":  date_ts,
            "ann_type": ann_type,
            "title":    row["title"][:500],
            "doc_id":   row.get("doc_id"),
            "pdf_url":  row.get("pdf_url"),
        }
        ann_records.append(ann)

    # Validate: reject if no announcements parsed at all (likely page error)
    if not raw_anns:
        log.warning("scrape_company(%s): 0 announcements parsed — page may be garbled; not overwriting DB", symbol)
    else:
        with db.get_db() as conn:
            for ann in ann_records:
                db.upsert_announcement(conn, ann)
            ann_count = len(ann_records)
        log.info("scrape_company(%s): %d announcements saved", symbol, ann_count)

    # Validate profile: at least market cap must be present
    if market_cap_thousands is None:
        log.warning("scrape_company(%s): profile stats missing — not overwriting fundamentals", symbol)
    else:
        with db.get_db() as conn:
            db.upsert_fundamentals_company(conn, symbol, fund_record)
        log.info("scrape_company(%s): fundamentals upserted (mcap=%.0f mn PKR)", symbol, market_cap_pkr_mn or 0)

    # Always stamp the scrape time so we don't re-fetch too soon
    with db.get_db() as conn:
        db.upsert_company_scrape_log(conn, symbol, ts_now)
        db.record_scrape_success(conn, f"company_{symbol}", ts_now, ann_count)

    return {
        "symbol":        symbol,
        "fundamentals":  fund_record,
        "announcements": ann_records,
    }


def is_company_stale(symbol: str) -> bool:
    """True when company page hasn't been scraped within COMPANY_STALE_SECS."""
    with db.get_db() as conn:
        last = db.announcements_last_fetched_for(conn, symbol)
    return last is None or (int(time.time()) - last) > COMPANY_STALE_SECS


# ── Feed scrapers ─────────────────────────────────────────────────────────────

def _fetch_feed(type_code: str, count: int = 50) -> list[dict]:
    """
    POST /announcements → parse HTML response → normalize records.
    type_code: 'C' = Companies, 'E' = PSX Notices.
    Returns list of {symbol, date_ts, ann_type, title, doc_id, pdf_url}.
    """
    # PSX notices use page="psx"; company announcements use page="annc"
    page_param = "psx" if type_code == "E" else "annc"
    try:
        r = _post(
            f"{BASE}/announcements",
            data={
                "type":      type_code,
                "symbol":    "",
                "query":     "",
                "count":     count,
                "offset":    0,
                "date_from": "",
                "date_to":   "",
                "page":      page_param,
            },
        )
    except Exception as e:
        log.error("_fetch_feed(type=%s): %s", type_code, e)
        return []

    symbol_fallback = "PSX" if type_code == "E" else None
    rows = parsing.parse_feed_table(r.text, symbol_fallback=symbol_fallback)
    log.info("_fetch_feed(type=%s): %d rows parsed", type_code, len(rows))

    results = []
    for row in rows:
        symbol  = row["symbol"].upper().strip()
        title   = row["title"].strip()
        ann_type = _classify_ann(title)
        date_ts  = _parse_ann_date_ts(row["date"])
        results.append({
            "symbol":   symbol,
            "date_ts":  date_ts,
            "ann_type": ann_type,
            "title":    title[:500],
            "doc_id":   row.get("doc_id"),
            "pdf_url":  row.get("pdf_url"),
        })
    return results


def scrape_feed_companies(count: int = 50) -> list[dict]:
    """
    Fetch the latest market-wide company announcements from POST /announcements.
    Deduplicates against the DB by doc_id. Returns rows saved.
    """
    ts_now = int(time.time())
    rows   = _fetch_feed("C", count=count)
    if not rows:
        with db.get_db() as conn:
            db.record_scrape_failure(conn, "announcements_feed", ts_now, "empty response")
        return []
    saved = 0
    with db.get_db() as conn:
        for ann in rows:
            db.upsert_announcement(conn, ann)
            saved += 1
        db.record_scrape_success(conn, "announcements_feed", ts_now, saved)
    log.info("scrape_feed_companies: %d announcements upserted", saved)
    return rows


def scrape_feed_psx(count: int = 50) -> list[dict]:
    """
    Fetch PSX notices from POST /announcements (type=E).
    PSX notice rows have no symbol; we store symbol as None/'PSX'.
    """
    ts_now = int(time.time())
    rows   = _fetch_feed("E", count=count)
    # PSX notices don't map to a single stock symbol
    for row in rows:
        if not row.get("symbol") or len(row["symbol"]) > 10:
            row["symbol"] = "PSX"
    if not rows:
        with db.get_db() as conn:
            db.record_scrape_failure(conn, "psx_notices_feed", ts_now, "empty response")
        return []
    saved = 0
    with db.get_db() as conn:
        for ann in rows:
            db.upsert_announcement(conn, ann)
            saved += 1
        db.record_scrape_success(conn, "psx_notices_feed", ts_now, saved)
    log.info("scrape_feed_psx: %d notices upserted", saved)
    return rows


# ── PDF extraction ────────────────────────────────────────────────────────────

def _pdf_path(doc_id: str) -> Path:
    PDF_CACHE_DIR.mkdir(exist_ok=True)
    return PDF_CACHE_DIR / f"{doc_id}.pdf"


def _extract_text_pdfplumber(path: Path) -> tuple[str, str]:
    """Return (text, status) using pdfplumber; status ∈ extracted/scanned/error."""
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            pages_text = []
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    pages_text.append(t)
            text = "\n".join(pages_text).strip()
            if not text:
                return "", "scanned"
            return text[:PDF_MAX_CHARS], "extracted"
    except Exception as e:
        log.warning("pdfplumber failed for %s: %s", path, e)
        return "", "error"


def _extract_text_pypdf(path: Path) -> tuple[str, str]:
    """Fallback to pypdf for text extraction."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        parts  = []
        for page in reader.pages:
            t = page.extract_text() or ""
            if t:
                parts.append(t)
        text = "\n".join(parts).strip()
        if not text:
            return "", "scanned"
        return text[:PDF_MAX_CHARS], "extracted"
    except Exception as e:
        log.warning("pypdf failed for %s: %s", path, e)
        return "", "error"


def fetch_and_extract_pdf(doc_id: str, pdf_url: str) -> tuple[str | None, str]:
    """
    Download PDF (once, cached by doc_id) and extract text.
    Returns (text_or_None, status) where status ∈ extracted/scanned/error.
    """
    path = _pdf_path(doc_id)

    # Download only if not already on disk
    if not path.exists():
        try:
            r = _get(pdf_url)
            path.write_bytes(r.content)
            log.info("PDF downloaded: doc_id=%s (%d bytes)", doc_id, len(r.content))
        except Exception as e:
            log.warning("PDF download failed doc_id=%s: %s", doc_id, e)
            return None, "error"

    # Try pdfplumber first, fall back to pypdf
    text, status = _extract_text_pdfplumber(path)
    if status == "error":
        text, status = _extract_text_pypdf(path)

    return text or None, status


def refresh_pdf_texts(limit: int = 10):
    """
    Download and extract text for the `limit` most recent announcements that
    have a pdf_url but no extracted text. Called from the daily refresh.
    """
    with db.get_db() as conn:
        pending = db.get_announcements_pending_pdf(conn, limit=limit)

    if not pending:
        log.debug("refresh_pdf_texts: nothing pending")
        return

    log.info("refresh_pdf_texts: %d PDFs to process", len(pending))
    for row in pending:
        doc_id  = row["doc_id"]
        pdf_url = row["pdf_url"]
        ann_id  = row["id"]
        if not doc_id or not pdf_url:
            continue
        text, status = fetch_and_extract_pdf(doc_id, pdf_url)
        with db.get_db() as conn:
            db.update_announcement_pdf(conn, ann_id, text, status)
        log.info("PDF %s: status=%s chars=%s", doc_id, status, len(text) if text else 0)
        # Rate-limit applies to PDF downloads too (same PSX server)


# ── Bulk refresh ──────────────────────────────────────────────────────────────

def refresh_companies(symbols: list[str], force: bool = False) -> int:
    """
    Scrape company pages for a list of symbols.
    Skips symbols scraped within COMPANY_STALE_SECS unless force=True.
    Returns total announcements saved.
    """
    total = 0
    for sym in symbols:
        if not force and not is_company_stale(sym):
            log.debug("scrape_company(%s): fresh, skipping", sym)
            continue
        result = scrape_company(sym)
        total += len(result.get("announcements") or [])
        time.sleep(RATE_LIMIT_SECS)  # extra courtesy delay between companies
    return total
