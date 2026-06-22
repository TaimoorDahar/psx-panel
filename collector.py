"""
Background data collector — polls PSX endpoints and writes to SQLite.
Runs as a daemon thread inside the FastAPI process.
"""
import logging
import re
import threading
import time
from datetime import datetime, date

import httpx
import pytz

import database as db
import parsing
import scraper
import validation

log = logging.getLogger("psx.collector")

PKT = pytz.timezone("Asia/Karachi")
BASE = "https://dps.psx.com.pk"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": BASE,
}
JSON_HEADERS = {**HEADERS, "Accept": "application/json, text/plain, */*"}

_client = httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True)


# ---------------------------------------------------------------------------
# Market hours
# ---------------------------------------------------------------------------

def market_status() -> str:
    """Return 'open', 'pre', or 'closed'."""
    now = datetime.now(PKT)
    if now.weekday() >= 5:
        return "closed"
    t = now.time()
    from datetime import time as T
    if T(9, 0) <= t < T(9, 15):
        return "pre"
    if T(9, 15) <= t <= T(15, 30):
        return "open"
    return "closed"


def today_open_ts() -> int:
    """Unix timestamp for 09:15 PKT today."""
    now = datetime.now(PKT)
    open_dt = now.replace(hour=9, minute=15, second=0, microsecond=0)
    return int(open_dt.timestamp())


# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------

def fetch_symbols() -> list[dict]:
    try:
        r = _client.get(f"{BASE}/symbols", headers=JSON_HEADERS)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.error("fetch_symbols: %s", e)
        return []


def fetch_market_watch() -> list[dict]:
    """Fetch and parse /market-watch. Used by verify.py for live spot-checks."""
    try:
        r = _client.get(f"{BASE}/market-watch")
        r.raise_for_status()
        results = parsing.parse_market_watch(r.text)
        log.info("market-watch: %d symbols", len(results))
        return results
    except Exception as e:
        log.error("fetch_market_watch: %s", e)
        return []


def fetch_indices() -> list[dict]:
    """Fetch and parse /indices/ using centralized parsing module."""
    try:
        r = _client.get(f"{BASE}/indices/")
        r.raise_for_status()
        results = parsing.parse_indices(r.text)
        log.info("indices: %d", len(results))
        return results
    except Exception as e:
        log.error("fetch_indices: %s", e)
        return []


def fetch_timeseries_eod(symbol: str) -> list[dict]:
    """Fetch end-of-day history from /timeseries/eod/{symbol}.
    Returns list of {date_ts, open, close, volume} dicts."""
    try:
        r = _client.get(f"{BASE}/timeseries/eod/{symbol}", headers=JSON_HEADERS)
        r.raise_for_status()
        data = r.json()
        if data.get("status") != 1:
            return []
        records = []
        for row in data.get("data", []):
            # [unix_ts, close, volume, open]
            if len(row) < 4:
                continue
            records.append({
                "date_ts": int(row[0]),
                "close":   float(row[1]),
                "volume":  int(row[2]),
                "open":    float(row[3]),
            })
        return records
    except Exception as e:
        log.error("fetch_timeseries_eod(%s): %s", symbol, e)
        return []


# ---------------------------------------------------------------------------
# Phase 2: fundamentals, payouts, announcements, investor flows
# ---------------------------------------------------------------------------

def _parse_amount_pct(detail: str) -> tuple[float | None, str]:
    """
    Parse payout detail like '60%(i) (D)' or '42.5%(F) (D)'.
    Returns (amount_pct, payout_type) where payout_type is 'cash'/'bonus'/'right'/'other'.
    """
    import re
    m = re.search(r'(\d+(?:\.\d+)?)%', detail)
    amount = float(m.group(1)) if m else None
    detail_up = detail.upper()
    if '(D)' in detail_up or 'DIVIDEND' in detail_up:
        ptype = 'cash'
    elif '(B)' in detail_up or 'BONUS' in detail_up:
        ptype = 'bonus'
    elif '(R)' in detail_up or 'RIGHT' in detail_up:
        ptype = 'right'
    else:
        ptype = 'other'
    return amount, ptype


def _parse_period(period_str: str) -> tuple[str | None, str | None]:
    """Parse '31/03/2026(IQ)' → ('2026-03-31', 'IQ')."""
    import re
    m = re.match(r'(\d{2})/(\d{2})/(\d{4})\(([A-Z]+)\)', period_str.strip())
    if not m:
        return None, None
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}", m.group(4)


def _parse_book_closure(bc: str) -> tuple[str | None, str | None]:
    """Parse '29/04/2026  - 30/04/2026' → ('2026-04-29', '2026-04-30')."""
    import re
    dates = re.findall(r'(\d{2})/(\d{2})/(\d{4})', bc)
    if len(dates) < 2:
        return None, None
    d1, d2 = dates[0], dates[1]
    return f"{d1[2]}-{d1[1]}-{d1[0]}", f"{d2[2]}-{d2[1]}-{d2[0]}"


def _parse_payout_ts(date_str: str) -> int:
    """Parse 'April 17, 2026 5:10 PM' → Unix timestamp (PKT)."""
    from datetime import datetime as _dt
    for fmt in ("%B %d, %Y %I:%M %p", "%B %d, %Y"):
        try:
            naive = _dt.strptime(date_str.strip(), fmt)
            return int(PKT.localize(naive).timestamp())
        except ValueError:
            continue
    return int(datetime.now(PKT).timestamp())


def _parse_ann_date_ts(date_str: str) -> int:
    """Parse 'Apr 28, 2026' → Unix timestamp at midnight PKT."""
    from datetime import datetime as _dt
    try:
        naive = _dt.strptime(date_str.strip(), "%b %d, %Y")
        return int(PKT.localize(naive.replace(hour=0, minute=0, second=0)).timestamp())
    except ValueError:
        return int(datetime.now(PKT).timestamp())


def _classify_ann(title: str) -> str:
    t = title.lower()
    if 'board meeting' in t:
        return 'board_meeting'
    if any(x in t for x in ['cash dividend', 'credit of', 'interim dividend', 'final dividend']):
        return 'dividend'
    if 'bonus' in t and 'dividend' not in t:
        return 'bonus'
    if 'right' in t and ('issue' in t or 'subscription' in t):
        return 'right'
    if any(x in t for x in ['financial result', 'quarterly report', 'annual report',
                             'half year', 'transmission of']):
        return 'result'
    return 'other'


def fetch_screener_fundamentals() -> list[dict]:
    """
    Fetch and parse /screener. Returns raw parsed rows from parsing.parse_screener().
    Caller (refresh_fundamentals) is responsible for validation and transformation.
    """
    try:
        r = _client.get(f"{BASE}/screener")
        r.raise_for_status()
        results = parsing.parse_screener(r.text)
        log.info("fetch_screener_fundamentals: %d raw rows", len(results))
        return results
    except Exception as e:
        log.error("fetch_screener_fundamentals: %s", e)
        return []


def fetch_payouts(symbol: str) -> list[dict]:
    """POST /company/payouts for symbol → list of structured payout records."""
    try:
        r = _client.post(
            f"{BASE}/company/payouts",
            data={"symbol": symbol},
            headers={**HEADERS, "X-Requested-With": "XMLHttpRequest"},
        )
        r.raise_for_status()
        raw_rows = parsing.parse_payouts(r.text)
    except Exception as e:
        log.error("fetch_payouts(%s): %s", symbol, e)
        return []

    results = []
    for row in raw_rows:
        ann_ts                  = _parse_payout_ts(row["date"])
        period_end, period_type = _parse_period(row["period"])
        amount_pct, payout_type = _parse_amount_pct(row["details"])
        book_from, book_to      = _parse_book_closure(row["book_closure"])
        if amount_pct is None:
            continue
        results.append({
            "announced_ts": ann_ts,
            "period_end":   period_end,
            "period_type":  period_type,
            "amount_pct":   amount_pct,
            "payout_type":  payout_type,
            "book_from":    book_from,
            "book_to":      book_to,
        })
    log.info("fetch_payouts(%s): %d records", symbol, len(results))
    return results


def fetch_company_announcements(symbol: str) -> list[dict]:
    """
    Scrape /company/{symbol} for all announcement tables.
    Delegates to scraper.scrape_company so doc_ids and pdf_urls are included.
    Returns list of normalized announcement dicts.
    """
    result = scraper.scrape_company(symbol)
    if "error" in result:
        return []
    return result.get("announcements", [])


def refresh_fundamentals() -> int:
    """Scrape screener and store fundamentals for all stocks. Returns rows saved."""
    ts_now = int(time.time())
    raw_rows = fetch_screener_fundamentals()

    valid, reason = validation.validate_screener(raw_rows)
    if not valid:
        log.warning("SCRAPE REJECTED screener: %s", reason)
        with db.get_db() as conn:
            db.record_scrape_failure(conn, "screener", ts_now, reason)
        return 0

    # Transform raw parse output → fundamentals records
    records = []
    for row in raw_rows:
        pe    = row["pe"]
        price = row["price"]
        mcap  = row["market_cap"]
        eps     = round(price / pe, 2)   if (price and pe and pe > 0) else None
        mcap_mn = round(mcap / 1_000_000, 2) if mcap else None
        records.append({
            "symbol":             row["symbol"],
            "pe":                 round(pe, 4)           if pe  else None,
            "pb":                 None,
            "eps":                eps,
            "market_cap_pkr_mn":  mcap_mn,
            "dividend_yield_pct": round(row["div_yield"], 4) if row["div_yield"] else None,
            "fetched_at":         ts_now,
        })

    if not records:
        return 0

    with db.get_db() as conn:
        db.upsert_fundamentals(conn, records)
        db.record_scrape_success(conn, "screener", ts_now, len(records))
    log.info("refresh_fundamentals: %d rows upserted", len(records))
    return len(records)


def refresh_payouts(symbol: str) -> int:
    """Refresh payout history for a single symbol."""
    records = fetch_payouts(symbol)
    if records:
        with db.get_db() as conn:
            db.upsert_payouts(conn, symbol, records)
    return len(records)


def refresh_announcements(symbols: list[str]) -> int:
    """
    Scrape company pages for fundamentals + announcements (with doc_ids + pdf_urls).
    Delegates to scraper.refresh_companies which enforces the rate limit.
    Returns total announcement rows saved.
    """
    total = scraper.refresh_companies(symbols)
    log.info("refresh_announcements: %d items saved for %d symbols", total, len(symbols))
    return total


# ---------------------------------------------------------------------------
# Initialise symbols + seed daily history for major stocks
# ---------------------------------------------------------------------------

_SEED_SYMBOLS = [
    "KSE100", "HBL", "OGDC", "LUCK", "PSO", "MCB", "UBL", "ENGRO",
    "MARI", "EFERT", "FFC", "PPL", "HUBC", "NBP", "BAFL",
]


def init_symbols():
    log.info("Loading symbol master list …")
    data = fetch_symbols()
    if not data:
        log.warning("Symbol list empty — PSX unreachable?")
        return
    with db.get_db() as conn:
        for item in data:
            db.upsert_symbol(
                conn,
                symbol=item.get("symbol", ""),
                name=item.get("name", ""),
                sector=item.get("sectorName", ""),
                is_etf=int(item.get("isETF", False)),
                is_debt=int(item.get("isDebt", False)),
                is_gem=int(item.get("isGEM", False)),
            )
    log.info("Symbols loaded: %d", len(data))


def seed_daily_history(symbol: str):
    """Fetch & store EOD history if not already in DB."""
    with db.get_db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM daily_ohlcv WHERE symbol=?", (symbol,)
        ).fetchone()[0]
        if count > 200:
            return  # already seeded

    log.info("Seeding daily history for %s …", symbol)
    records = fetch_timeseries_eod(symbol)
    if not records:
        return
    with db.get_db() as conn:
        db.upsert_daily_ohlcv(conn, symbol, records)
    log.info("  %s: %d records", symbol, len(records))


def seed_all_history():
    for sym in _SEED_SYMBOLS:
        seed_daily_history(sym)
        time.sleep(0.3)  # be polite


# ---------------------------------------------------------------------------
# Polling loop
# ---------------------------------------------------------------------------

def _poll():
    ts = int(time.time())

    # ── Market watch ──────────────────────────────────────────────────────────
    market = fetch_market_watch()

    with db.get_db() as conn:
        prev_map = db.get_prev_price_map(conn)

    valid_mw, reason_mw = validation.validate_market_watch(market, prev_map)
    if valid_mw:
        with db.get_db() as conn:
            db.bulk_insert_snapshots(conn, ts, market)
            db.record_scrape_success(conn, "market_watch", ts, len(market))
    else:
        log.warning("SCRAPE REJECTED market_watch: %s", reason_mw)
        with db.get_db() as conn:
            db.record_scrape_failure(conn, "market_watch", ts, reason_mw)

    # ── Indices ───────────────────────────────────────────────────────────────
    indices = fetch_indices()

    valid_ix, reason_ix = validation.validate_indices(indices)
    if valid_ix:
        with db.get_db() as conn:
            db.bulk_insert_index_snapshots(conn, ts, indices)
            db.record_scrape_success(conn, "indices", ts, len(indices))
    else:
        log.warning("SCRAPE REJECTED indices: %s", reason_ix)
        with db.get_db() as conn:
            db.record_scrape_failure(conn, "indices", ts, reason_ix)

    log.info("poll @%d — mkt=%d (valid=%s) idx=%d (valid=%s)",
             ts, len(market), valid_mw, len(indices), valid_ix)


def _backfill_running() -> bool:
    """Check DB flag set by backfill.py to throttle polling during bulk fetches."""
    try:
        with db.get_db() as conn:
            return db.get_config(conn, "backfill_running") == "1"
    except Exception:
        return False


_DAILY_REFRESH_INTERVAL = 23 * 3600  # 23 hours: run once per day

# ── EOD snapshot ──────────────────────────────────────────────────────────────

_eod_done_date: str | None = None  # tracks which calendar date we've snapshotted


def _run_eod_snapshot():
    """
    Pull fresh /timeseries/eod/ for watchlist + seed symbols after market close.
    Triggered once per calendar day in the 15:35–16:30 PKT window so the closing
    price lands in daily_ohlcv even when intraday polling was flaky all session.
    """
    global _eod_done_date
    today_str = datetime.now(PKT).strftime("%Y-%m-%d")
    if _eod_done_date == today_str:
        return
    log.info("EOD snapshot: refreshing daily OHLCV for key symbols")
    with db.get_db() as conn:
        watchlist = db.get_watchlist(conn)
    symbols = list(dict.fromkeys(watchlist + _SEED_SYMBOLS))
    saved = 0
    for sym in symbols:
        records = fetch_timeseries_eod(sym)
        if not records:
            continue
        # PSX returns newest-first; take only the most recent row to minimise writes
        latest = records[0]
        with db.get_db() as conn:
            db.upsert_daily_ohlcv(conn, sym, [latest])
        saved += 1
        time.sleep(0.5)
    _eod_done_date = today_str
    log.info("EOD snapshot done: %d symbols updated", saved)


def _maybe_daily_refresh():
    """
    Run fundamentals + company-page scrapes + feed scrapers at most once per 23 h.
    Adds PDF text extraction for the most recent pending announcements.
    """
    try:
        with db.get_db() as conn:
            last = db.fundamentals_last_fetched(conn)
        now = int(time.time())
        if last and (now - last) < _DAILY_REFRESH_INTERVAL:
            return
        log.info("Daily refresh: fundamentals + announcements + feeds")
        refresh_fundamentals()
        with db.get_db() as conn:
            watchlist = db.get_watchlist(conn)
        to_refresh = list(dict.fromkeys(watchlist + _SEED_SYMBOLS))
        refresh_announcements(to_refresh)
        # Market-wide feeds (company announcements + PSX notices)
        scraper.scrape_feed_companies(count=50)
        scraper.scrape_feed_psx(count=50)
        # Extract PDF text for the most recent pending announcements
        scraper.refresh_pdf_texts(limit=10)
    except Exception as e:
        log.error("_maybe_daily_refresh: %s", e)


def _consecutive_failures() -> int:
    """Read market_watch consecutive failure count from scrape_health."""
    try:
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT consecutive_failures FROM scrape_health WHERE source='market_watch'",
            ).fetchone()
            return row[0] if row else 0
    except Exception:
        return 0


def _run_collector():
    """Thread target: poll every 30 s during market hours, 5 min otherwise.
    Backs off exponentially on consecutive PSX failures (max 5 min).
    Triggers an EOD snapshot at 15:35–16:30 PKT to capture closing prices."""
    log.info("Collector thread started")
    from datetime import time as T
    while True:
        now    = datetime.now(PKT)
        status = market_status()

        # EOD snapshot window: once per day between 15:35 and 16:30 PKT
        if T(15, 35) <= now.time() <= T(16, 30) and now.weekday() < 5:
            try:
                _run_eod_snapshot()
            except Exception as e:
                log.error("EOD snapshot error: %s", e)

        if status in ("open", "pre"):
            try:
                _poll()
            except Exception as e:
                log.error("poll error: %s", e)

            if _backfill_running():
                time.sleep(120)
            else:
                # Exponential backoff: 30 s base, doubles per consecutive failure, cap 300 s
                failures = _consecutive_failures()
                sleep_s  = min(30 * (2 ** min(failures, 3)), 300)
                if failures > 0:
                    log.debug("adaptive backoff: %d consecutive failures → sleeping %ds", failures, sleep_s)
                time.sleep(sleep_s)
        else:
            _maybe_daily_refresh()
            time.sleep(300)


_collector_thread: threading.Thread | None = None


def start():
    global _collector_thread
    db.init_db()
    init_symbols()

    # Seed daily history + Phase 2 refresh in background so startup is fast
    def _background_init():
        seed_all_history()
        _maybe_daily_refresh()

    t = threading.Thread(target=_background_init, daemon=True)
    t.start()

    # Do an immediate poll so the dashboard isn't empty on first load
    try:
        _poll()
    except Exception as e:
        log.error("initial poll: %s", e)

    _collector_thread = threading.Thread(target=_run_collector, daemon=True)
    _collector_thread.start()
