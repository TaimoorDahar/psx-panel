import sqlite3
import os
import time
from contextlib import contextmanager

DB_PATH = os.path.join(os.path.dirname(__file__), "psx.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols (
    symbol  TEXT PRIMARY KEY,
    name    TEXT,
    sector  TEXT,
    is_etf  INTEGER DEFAULT 0,
    is_debt INTEGER DEFAULT 0,
    is_gem  INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    symbol      TEXT NOT NULL,
    ldcp        REAL,
    open        REAL,
    high        REAL,
    low         REAL,
    current     REAL,
    change      REAL,
    change_pct  REAL,
    volume      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_snap_sym_ts ON market_snapshots(symbol, ts DESC);
CREATE INDEX IF NOT EXISTS idx_snap_ts    ON market_snapshots(ts DESC);

CREATE TABLE IF NOT EXISTS index_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    code        TEXT NOT NULL,
    value       REAL,
    change      REAL,
    change_pct  REAL
);
CREATE INDEX IF NOT EXISTS idx_idx_code_ts ON index_snapshots(code, ts DESC);

CREATE TABLE IF NOT EXISTS daily_ohlcv (
    symbol   TEXT    NOT NULL,
    date_ts  INTEGER NOT NULL,
    open     REAL,
    close    REAL,
    volume   INTEGER,
    PRIMARY KEY (symbol, date_ts)
);
CREATE INDEX IF NOT EXISTS idx_daily_sym ON daily_ohlcv(symbol, date_ts DESC);

CREATE TABLE IF NOT EXISTS watchlist (
    symbol   TEXT    PRIMARY KEY,
    added_ts INTEGER NOT NULL
);

-- Backfill progress tracking
CREATE TABLE IF NOT EXISTS backfill_status (
    symbol       TEXT    PRIMARY KEY,
    status       TEXT    NOT NULL,   -- 'done','skipped','no_data','failed'
    rows_saved   INTEGER DEFAULT 0,
    attempted_at INTEGER,
    error        TEXT
);

-- Generic key/value config (used for backfill_running flag etc.)
CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Phase 2: fundamentals from screener (PE, yield, market cap)
CREATE TABLE IF NOT EXISTS fundamentals (
    symbol              TEXT PRIMARY KEY,
    pe                  REAL,
    pb                  REAL,
    eps                 REAL,
    market_cap_pkr_mn   REAL,
    dividend_yield_pct  REAL,
    fetched_at          INTEGER NOT NULL
);

-- Phase 2: per-symbol dividend / bonus payout history
CREATE TABLE IF NOT EXISTS payouts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol       TEXT    NOT NULL,
    announced_ts INTEGER NOT NULL,
    period_end   TEXT,
    period_type  TEXT,
    amount_pct   REAL,
    payout_type  TEXT,
    book_from    TEXT,
    book_to      TEXT,
    UNIQUE(symbol, announced_ts, amount_pct)
);
CREATE INDEX IF NOT EXISTS idx_payouts_sym ON payouts(symbol, announced_ts DESC);

-- Phase 2: company-specific and market-wide announcements
CREATE TABLE IF NOT EXISTS announcements (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol   TEXT,
    date_ts  INTEGER NOT NULL,
    ann_type TEXT    NOT NULL,
    title    TEXT    NOT NULL,
    UNIQUE(symbol, date_ts, title)
);
CREATE INDEX IF NOT EXISTS idx_ann_sym_ts ON announcements(symbol, date_ts DESC);
CREATE INDEX IF NOT EXISTS idx_ann_ts     ON announcements(date_ts DESC);

-- Phase 2: FIPI/LIPI daily investor flows (populated when source becomes available)
CREATE TABLE IF NOT EXISTS investor_flows (
    date_ts         INTEGER NOT NULL PRIMARY KEY,
    fipi_net_usd_mn REAL,
    lipi_net_usd_mn REAL
);

-- Phase 4: per-company scrape tracking (last time we fetched the company page)
CREATE TABLE IF NOT EXISTS company_scrape_log (
    symbol         TEXT    PRIMARY KEY,
    last_fetched_ts INTEGER NOT NULL
);

-- Phase 3: per-source scrape health (one row per source name)
CREATE TABLE IF NOT EXISTS scrape_health (
    source               TEXT    PRIMARY KEY,
    last_success_ts      INTEGER,
    last_attempt_ts      INTEGER,
    consecutive_failures INTEGER DEFAULT 0,
    rows_last_scrape     INTEGER,
    last_failure_reason  TEXT
);

-- Phase 3: rolling failure log for 24h failure counting
CREATE TABLE IF NOT EXISTS scrape_failure_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     INTEGER NOT NULL,
    source TEXT    NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_fail_log_src_ts ON scrape_failure_log(source, ts DESC);
"""


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(_SCHEMA)
    _migrate()


def _migrate():
    """Add columns/indexes introduced in Phase 4 to existing databases."""
    migrations = [
        # announcements: doc_id dedup + PDF storage
        "ALTER TABLE announcements ADD COLUMN doc_id TEXT",
        "ALTER TABLE announcements ADD COLUMN pdf_url TEXT",
        "ALTER TABLE announcements ADD COLUMN pdf_text TEXT",
        "ALTER TABLE announcements ADD COLUMN pdf_text_status TEXT",
        # fundamentals: company-page equity profile fields
        "ALTER TABLE fundamentals ADD COLUMN shares_outstanding INTEGER",
        "ALTER TABLE fundamentals ADD COLUMN free_float_pct REAL",
        "ALTER TABLE fundamentals ADD COLUMN company_fetched_at INTEGER",
        # Partial unique index on doc_id (NULLs are excluded, no conflict)
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ann_doc_id ON announcements(doc_id) WHERE doc_id IS NOT NULL",
    ]
    with get_db() as conn:
        for stmt in migrations:
            try:
                conn.execute(stmt)
            except Exception:
                pass  # column/index already exists


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------

def latest_snapshot_ts(conn) -> int | None:
    row = conn.execute("SELECT MAX(ts) FROM market_snapshots").fetchone()
    return row[0]


def get_latest_market(conn) -> list[dict]:
    ts = latest_snapshot_ts(conn)
    if ts is None:
        return []
    rows = conn.execute("""
        SELECT ms.symbol, s.name, s.sector,
               ms.ldcp, ms.open, ms.high, ms.low,
               ms.current, ms.change, ms.change_pct, ms.volume
        FROM market_snapshots ms
        LEFT JOIN symbols s ON ms.symbol = s.symbol
        WHERE ms.ts = ? AND (s.is_etf = 0 OR s.is_etf IS NULL)
              AND (s.is_debt = 0 OR s.is_debt IS NULL)
    """, (ts,)).fetchall()
    return [dict(r) for r in rows]


def get_kse100_intraday(conn, today_start_ts: int) -> list[dict]:
    rows = conn.execute("""
        SELECT ts, value, change_pct
        FROM index_snapshots
        WHERE code = 'KSE100' AND ts >= ?
        ORDER BY ts ASC
    """, (today_start_ts,)).fetchall()
    return [dict(r) for r in rows]


def get_kse100_latest(conn) -> dict | None:
    row = conn.execute("""
        SELECT * FROM index_snapshots
        WHERE code = 'KSE100'
        ORDER BY ts DESC LIMIT 1
    """).fetchone()
    return dict(row) if row else None


def get_all_indices_latest(conn) -> list[dict]:
    rows = conn.execute("""
        SELECT i1.*
        FROM index_snapshots i1
        INNER JOIN (
            SELECT code, MAX(ts) AS max_ts
            FROM index_snapshots GROUP BY code
        ) i2 ON i1.code = i2.code AND i1.ts = i2.max_ts
    """).fetchall()
    return [dict(r) for r in rows]


def get_sector_performance(conn) -> list[dict]:
    ts = latest_snapshot_ts(conn)
    if ts is None:
        return []
    rows = conn.execute("""
        SELECT s.sector,
               COUNT(*)                                              AS total,
               SUM(CASE WHEN ms.change_pct > 0   THEN 1 ELSE 0 END) AS advances,
               SUM(CASE WHEN ms.change_pct < 0   THEN 1 ELSE 0 END) AS declines,
               AVG(ms.change_pct)                                    AS avg_change_pct
        FROM market_snapshots ms
        JOIN symbols s ON ms.symbol = s.symbol
        WHERE ms.ts = ? AND s.is_etf = 0 AND s.is_debt = 0
        GROUP BY s.sector
        ORDER BY avg_change_pct DESC
    """, (ts,)).fetchall()
    return [dict(r) for r in rows]


def get_daily_ohlcv(conn, symbol: str, limit: int = 500) -> list[dict]:
    rows = conn.execute("""
        SELECT date_ts, open, close, volume FROM (
            SELECT date_ts, open, close, volume
            FROM daily_ohlcv
            WHERE symbol = ?
            ORDER BY date_ts DESC
            LIMIT ?
        ) ORDER BY date_ts ASC
    """, (symbol, limit)).fetchall()
    return [dict(r) for r in rows]


def get_intraday_snapshots(conn, symbol: str, today_start_ts: int) -> list[dict]:
    rows = conn.execute("""
        SELECT ts, open, high, low, current AS close, volume
        FROM market_snapshots
        WHERE symbol = ? AND ts >= ?
        ORDER BY ts ASC
    """, (symbol, today_start_ts)).fetchall()
    return [dict(r) for r in rows]


def get_symbol_info(conn, symbol: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM symbols WHERE symbol = ?", (symbol,)
    ).fetchone()
    return dict(row) if row else None


def get_all_symbols(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM symbols WHERE is_debt = 0 ORDER BY symbol"
    ).fetchall()
    return [dict(r) for r in rows]


def get_watchlist(conn) -> list[str]:
    rows = conn.execute(
        "SELECT symbol FROM watchlist ORDER BY added_ts DESC"
    ).fetchall()
    return [r["symbol"] for r in rows]


def upsert_symbol(conn, symbol: str, name: str, sector: str,
                  is_etf: int, is_debt: int, is_gem: int):
    conn.execute("""
        INSERT INTO symbols(symbol, name, sector, is_etf, is_debt, is_gem)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            name=excluded.name, sector=excluded.sector
    """, (symbol, name, sector, is_etf, is_debt, is_gem))


def bulk_insert_snapshots(conn, ts: int, rows: list[dict]):
    conn.executemany("""
        INSERT INTO market_snapshots
            (ts, symbol, ldcp, open, high, low, current, change, change_pct, volume)
        VALUES(:ts,:symbol,:ldcp,:open,:high,:low,:current,:change,:change_pct,:volume)
    """, [{**r, "ts": ts} for r in rows])


def bulk_insert_index_snapshots(conn, ts: int, rows: list[dict]):
    conn.executemany("""
        INSERT INTO index_snapshots(ts, code, value, change, change_pct)
        VALUES(:ts,:code,:value,:change,:change_pct)
    """, [{**r, "ts": ts} for r in rows])


def upsert_daily_ohlcv(conn, symbol: str, records: list[dict]):
    conn.executemany("""
        INSERT INTO daily_ohlcv(symbol, date_ts, open, close, volume)
        VALUES(:symbol,:date_ts,:open,:close,:volume)
        ON CONFLICT(symbol, date_ts) DO UPDATE SET
            open=excluded.open, close=excluded.close, volume=excluded.volume
    """, [{"symbol": symbol, **r} for r in records])


def get_config(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_config(conn, key: str, value: str):
    conn.execute("INSERT OR REPLACE INTO config(key,value) VALUES(?,?)", (key, value))


# ── Phase 2 query helpers ─────────────────────────────────────────────────────

def get_fundamentals(conn, symbol: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM fundamentals WHERE symbol=?", (symbol,)
    ).fetchone()
    return dict(row) if row else None


def upsert_fundamentals(conn, records: list[dict]):
    conn.executemany("""
        INSERT INTO fundamentals
            (symbol, pe, pb, eps, market_cap_pkr_mn, dividend_yield_pct, fetched_at)
        VALUES(:symbol,:pe,:pb,:eps,:market_cap_pkr_mn,:dividend_yield_pct,:fetched_at)
        ON CONFLICT(symbol) DO UPDATE SET
            pe=excluded.pe, pb=excluded.pb, eps=excluded.eps,
            market_cap_pkr_mn=excluded.market_cap_pkr_mn,
            dividend_yield_pct=excluded.dividend_yield_pct,
            fetched_at=excluded.fetched_at
    """, records)


def get_payouts(conn, symbol: str, limit: int = 20) -> list[dict]:
    rows = conn.execute("""
        SELECT * FROM payouts WHERE symbol=?
        ORDER BY announced_ts DESC LIMIT ?
    """, (symbol, limit)).fetchall()
    return [dict(r) for r in rows]


def upsert_payouts(conn, symbol: str, records: list[dict]):
    conn.executemany("""
        INSERT OR IGNORE INTO payouts
            (symbol, announced_ts, period_end, period_type,
             amount_pct, payout_type, book_from, book_to)
        VALUES(:symbol,:announced_ts,:period_end,:period_type,
               :amount_pct,:payout_type,:book_from,:book_to)
    """, [{"symbol": symbol, **r} for r in records])


def get_announcements(conn, symbol: str | None, since_ts: int, limit: int = 50) -> list[dict]:
    if symbol:
        rows = conn.execute("""
            SELECT * FROM announcements
            WHERE symbol=? AND date_ts >= ?
            ORDER BY date_ts DESC LIMIT ?
        """, (symbol, since_ts, limit)).fetchall()
    else:
        rows = conn.execute("""
            SELECT * FROM announcements
            WHERE date_ts >= ?
            ORDER BY date_ts DESC LIMIT ?
        """, (since_ts, limit)).fetchall()
    return [dict(r) for r in rows]


def get_upcoming_announcements(conn, symbol: str, horizon_ts: int) -> list[dict]:
    """Announcements for symbol with date_ts >= today (used by get_stock_brief caveats)."""
    rows = conn.execute("""
        SELECT * FROM announcements
        WHERE symbol=? AND date_ts >= ?
        ORDER BY date_ts ASC LIMIT 3
    """, (symbol, horizon_ts)).fetchall()
    return [dict(r) for r in rows]


def upsert_announcement(conn, ann: dict):
    """
    Upsert an announcement, deduping by doc_id when present.

    Strategy:
    1. If doc_id given and row with that doc_id exists → update metadata only
       (never overwrite existing pdf_text with NULL).
    2. If doc_id given but not found → try to backfill doc_id onto an existing
       title-deduped row (old rows inserted without doc_id), then insert if new.
    3. No doc_id → INSERT OR IGNORE on (symbol, date_ts, title) unique constraint.
    """
    doc_id  = ann.get("doc_id")
    title   = (ann.get("title") or "")[:500]
    pdf_url = ann.get("pdf_url")

    if doc_id:
        existing = conn.execute(
            "SELECT id FROM announcements WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE announcements SET ann_type=?, pdf_url=COALESCE(?, pdf_url) WHERE doc_id=?",
                (ann.get("ann_type"), pdf_url, doc_id),
            )
            return
        # Try to backfill doc_id onto a pre-existing title-deduped row
        updated = conn.execute("""
            UPDATE announcements SET doc_id=?, pdf_url=COALESCE(?, pdf_url)
            WHERE symbol=? AND date_ts=? AND title=? AND doc_id IS NULL
        """, (doc_id, pdf_url, ann.get("symbol"), ann.get("date_ts"), title)).rowcount
        if updated:
            return
        # Genuinely new announcement
        conn.execute("""
            INSERT OR IGNORE INTO announcements(symbol, date_ts, ann_type, title, doc_id, pdf_url)
            VALUES(?,?,?,?,?,?)
        """, (ann.get("symbol"), ann.get("date_ts"), ann.get("ann_type"), title, doc_id, pdf_url))
    else:
        conn.execute("""
            INSERT OR IGNORE INTO announcements(symbol, date_ts, ann_type, title)
            VALUES(:symbol,:date_ts,:ann_type,:title)
        """, {**ann, "title": title})


def get_investor_flows(conn, since_ts: int, limit: int = 60) -> list[dict]:
    rows = conn.execute("""
        SELECT * FROM investor_flows WHERE date_ts >= ?
        ORDER BY date_ts ASC LIMIT ?
    """, (since_ts, limit)).fetchall()
    return [dict(r) for r in rows]


def upsert_investor_flow(conn, record: dict):
    conn.execute("""
        INSERT OR REPLACE INTO investor_flows(date_ts, fipi_net_usd_mn, lipi_net_usd_mn)
        VALUES(:date_ts,:fipi_net_usd_mn,:lipi_net_usd_mn)
    """, record)


def get_unusual_volume_stocks(conn, threshold: float, limit: int = 30) -> list[dict]:
    """
    Return symbols where today's volume >= threshold × 20-day average.
    Uses a window function (SQLite 3.25+) to compute the rolling average in one pass.
    """
    snap_ts = conn.execute("SELECT MAX(ts) FROM market_snapshots").fetchone()[0]
    if snap_ts is None:
        return []
    rows = conn.execute("""
        WITH ranked AS (
            SELECT symbol, volume, date_ts,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date_ts DESC) AS rn
            FROM daily_ohlcv
        ),
        avgs AS (
            SELECT symbol, AVG(CAST(volume AS REAL)) AS avg_20d
            FROM ranked WHERE rn <= 20
            GROUP BY symbol HAVING COUNT(*) >= 10
        )
        SELECT ms.symbol, ms.volume AS volume_today, ms.change_pct,
               a.avg_20d,
               ROUND(ms.volume * 1.0 / a.avg_20d, 2) AS ratio
        FROM market_snapshots ms
        JOIN avgs a ON ms.symbol = a.symbol
        WHERE ms.ts = ?
          AND ms.volume > 0
          AND a.avg_20d > 0
          AND (ms.volume * 1.0 / a.avg_20d) >= ?
        ORDER BY ratio DESC
        LIMIT ?
    """, (snap_ts, threshold, limit)).fetchall()
    return [dict(r) for r in rows]


def fundamentals_last_fetched(conn) -> int | None:
    row = conn.execute("SELECT MAX(fetched_at) FROM fundamentals").fetchone()
    return row[0] if row else None


def announcements_last_fetched_for(conn, symbol: str) -> int | None:
    """Return the last time we scraped the company page for this symbol."""
    row = conn.execute(
        "SELECT last_fetched_ts FROM company_scrape_log WHERE symbol=?", (symbol,)
    ).fetchone()
    return row[0] if row else None


def get_prev_price_map(conn) -> dict[str, float]:
    """Return {symbol: current_price} from the most recent successful snapshot."""
    ts = latest_snapshot_ts(conn)
    if ts is None:
        return {}
    rows = conn.execute(
        "SELECT symbol, current FROM market_snapshots WHERE ts=? AND current IS NOT NULL AND current > 0",
        (ts,),
    ).fetchall()
    return {r["symbol"]: r["current"] for r in rows}


def record_scrape_success(conn, source: str, ts: int, rows: int):
    conn.execute(
        """
        INSERT INTO scrape_health
            (source, last_success_ts, last_attempt_ts, consecutive_failures,
             rows_last_scrape, last_failure_reason)
        VALUES(?,?,?,0,?,NULL)
        ON CONFLICT(source) DO UPDATE SET
            last_success_ts=excluded.last_success_ts,
            last_attempt_ts=excluded.last_attempt_ts,
            consecutive_failures=0,
            rows_last_scrape=excluded.rows_last_scrape,
            last_failure_reason=NULL
        """,
        (source, ts, ts, rows),
    )


def record_scrape_failure(conn, source: str, ts: int, reason: str):
    conn.execute(
        """
        INSERT INTO scrape_health
            (source, last_attempt_ts, consecutive_failures, last_failure_reason)
        VALUES(?,?,1,?)
        ON CONFLICT(source) DO UPDATE SET
            last_attempt_ts=excluded.last_attempt_ts,
            consecutive_failures=consecutive_failures+1,
            last_failure_reason=excluded.last_failure_reason
        """,
        (source, ts, reason),
    )
    conn.execute(
        "INSERT INTO scrape_failure_log(ts, source, reason) VALUES(?,?,?)",
        (ts, source, reason),
    )
    # Prune log entries older than 25 hours to keep the table bounded
    conn.execute(
        "DELETE FROM scrape_failure_log WHERE source=? AND ts < ?",
        (source, ts - 25 * 3600),
    )


def get_source_health(conn, source: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM scrape_health WHERE source=?", (source,)
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    now_ts = int(time.time())
    result["failures_24h"] = conn.execute(
        "SELECT COUNT(*) FROM scrape_failure_log WHERE source=? AND ts >= ?",
        (source, now_ts - 86400),
    ).fetchone()[0]
    return result


def get_all_source_health(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM scrape_health ORDER BY source").fetchall()
    now_ts = int(time.time())
    result = []
    for r in rows:
        row = dict(r)
        row["failures_24h"] = conn.execute(
            "SELECT COUNT(*) FROM scrape_failure_log WHERE source=? AND ts >= ?",
            (row["source"], now_ts - 86400),
        ).fetchone()[0]
        result.append(row)
    return result


def get_coverage_report(conn) -> dict:
    """Aggregate data-coverage statistics across all symbols."""
    from datetime import date

    total_syms = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    total_rows = conn.execute("SELECT COUNT(*) FROM daily_ohlcv").fetchone()[0]

    counts = conn.execute("""
        SELECT d.symbol, COUNT(*) as cnt, MIN(d.date_ts) as min_ts, MAX(d.date_ts) as max_ts,
               s.is_debt, s.is_etf, s.is_gem
        FROM daily_ohlcv d
        JOIN symbols s ON d.symbol = s.symbol
        GROUP BY d.symbol
    """).fetchall()

    full      = [r for r in counts if r["cnt"] >= 1000]
    partial   = [r for r in counts if 20 <= r["cnt"] < 1000]
    thin      = [r for r in counts if 0 < r["cnt"] < 20]
    no_data_r = conn.execute("""
        SELECT symbol FROM backfill_status WHERE status IN ('no_data','failed')
    """).fetchall()
    failed_r  = conn.execute("""
        SELECT symbol, error FROM backfill_status WHERE status = 'failed'
    """).fetchall()

    # Per-symbol detail for key stocks
    key_syms = ["KSE100", "HBL", "ENGRO", "LUCK", "OGDC", "MEBL"]
    detail   = {}
    for sym in key_syms:
        row = conn.execute("""
            SELECT COUNT(*) as cnt, MIN(date_ts) as min_ts, MAX(date_ts) as max_ts
            FROM daily_ohlcv WHERE symbol=?
        """, (sym,)).fetchone()
        if row and row["cnt"]:
            detail[sym] = {
                "records":  row["cnt"],
                "earliest": date.fromtimestamp(row["min_ts"]).isoformat(),
                "latest":   date.fromtimestamp(row["max_ts"]).isoformat(),
            }
        else:
            detail[sym] = {"records": 0, "earliest": None, "latest": None}

    # 200-day MA coverage
    ma200_ready = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT symbol, COUNT(*) as c FROM daily_ohlcv GROUP BY symbol HAVING c >= 200
        )
    """).fetchone()[0]

    return {
        "total_symbols":   total_syms,
        "total_ohlcv_rows": total_rows,
        "full_history":    len(full),      # >= 1000 days
        "partial_history": len(partial),   # 20–999 days
        "thin_history":    len(thin),      # 1–19 days
        "no_data":         len(no_data_r),
        "ma200_ready":     ma200_ready,    # symbols with >= 200 records
        "key_symbols":     detail,
        "failed":          [{"symbol": r[0], "error": r[1]} for r in failed_r],
    }


# ── Phase 4 helpers ────────────────────────────────────────────────────────────

def upsert_company_scrape_log(conn, symbol: str, ts: int):
    conn.execute("""
        INSERT INTO company_scrape_log(symbol, last_fetched_ts) VALUES(?,?)
        ON CONFLICT(symbol) DO UPDATE SET last_fetched_ts=excluded.last_fetched_ts
    """, (symbol, ts))


def upsert_fundamentals_company(conn, symbol: str, record: dict):
    """Upsert company-page derived fields into fundamentals (non-destructive)."""
    conn.execute("""
        INSERT INTO fundamentals(symbol, pe, pb, eps, market_cap_pkr_mn,
                                 dividend_yield_pct, fetched_at,
                                 shares_outstanding, free_float_pct, company_fetched_at)
        VALUES(:symbol, :pe, :pb, :eps, :market_cap_pkr_mn,
               :dividend_yield_pct, :fetched_at,
               :shares_outstanding, :free_float_pct, :company_fetched_at)
        ON CONFLICT(symbol) DO UPDATE SET
            eps                 = COALESCE(excluded.eps, eps),
            market_cap_pkr_mn   = COALESCE(excluded.market_cap_pkr_mn, market_cap_pkr_mn),
            shares_outstanding  = COALESCE(excluded.shares_outstanding, shares_outstanding),
            free_float_pct      = COALESCE(excluded.free_float_pct, free_float_pct),
            company_fetched_at  = excluded.company_fetched_at
    """, {
        "symbol":             symbol,
        "pe":                 None,
        "pb":                 None,
        "eps":                record.get("eps"),
        "market_cap_pkr_mn":  record.get("market_cap_pkr_mn"),
        "dividend_yield_pct": None,
        "fetched_at":         record.get("company_fetched_at", 0),
        "shares_outstanding": record.get("shares_outstanding"),
        "free_float_pct":     record.get("free_float_pct"),
        "company_fetched_at": record.get("company_fetched_at"),
    })


def get_announcements_pending_pdf(conn, limit: int = 20) -> list[dict]:
    """Announcements with a pdf_url but no extracted text yet."""
    rows = conn.execute("""
        SELECT id, doc_id, pdf_url FROM announcements
        WHERE pdf_url IS NOT NULL AND pdf_text IS NULL AND pdf_text_status IS NULL
        ORDER BY date_ts DESC LIMIT ?
    """, (limit,)).fetchall()
    return [dict(r) for r in rows]


def update_announcement_pdf(conn, ann_id: int, text: str | None, status: str):
    conn.execute(
        "UPDATE announcements SET pdf_text=?, pdf_text_status=? WHERE id=?",
        (text, status, ann_id),
    )


# ── Phase 5: bulk analytics queries ──────────────────────────────────────────

def get_rs_bulk_data(conn, min_avg_vol: int = 50000) -> list[dict]:
    """
    Single-pass window-function query returning per-symbol prices at
    1M/3M/6M/12M lookbacks plus SMA50/SMA200 and 20-day avg volume.
    Used by relative strength ranking, sector strength, and quality scoring.
    """
    rows = conn.execute("""
        WITH ranked AS (
            SELECT symbol, close, volume,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date_ts DESC) AS rn
            FROM daily_ohlcv
            WHERE close IS NOT NULL AND close > 0
        ),
        summary AS (
            SELECT
                symbol,
                MAX(CASE WHEN rn = 1   THEN close END)  AS price_now,
                MAX(CASE WHEN rn = 23  THEN close END)  AS price_1m,
                MAX(CASE WHEN rn = 67  THEN close END)  AS price_3m,
                MAX(CASE WHEN rn = 133 THEN close END)  AS price_6m,
                MAX(CASE WHEN rn = 253 THEN close END)  AS price_12m,
                AVG(CASE WHEN rn <= 50  THEN close END) AS sma50,
                AVG(CASE WHEN rn <= 200 THEN close END) AS sma200,
                AVG(CASE WHEN rn <= 20 AND volume > 0
                         THEN CAST(volume AS REAL) END) AS avg_vol_20d,
                COUNT(*) AS data_days
            FROM ranked
            WHERE rn <= 253
            GROUP BY symbol
            HAVING price_now IS NOT NULL
        )
        SELECT s.symbol, sym.name, sym.sector,
               s.price_now, s.price_1m, s.price_3m, s.price_6m, s.price_12m,
               s.sma50, s.sma200, s.avg_vol_20d, s.data_days
        FROM summary s
        JOIN symbols sym ON s.symbol = sym.symbol
        WHERE sym.is_debt = 0 AND sym.is_etf = 0
          AND s.avg_vol_20d >= ?
          AND s.data_days  >= 20
    """, (min_avg_vol,)).fetchall()
    return [dict(r) for r in rows]


def get_breakout_candidates_bulk(conn, min_avg_vol: int = 50000) -> list[dict]:
    """
    Bulk query for breakout scanner.  Returns key price levels, SMA levels
    (including yesterday's SMA50 approximation for crossover detection),
    and volume data for all liquid equity symbols with >= 50 days of history.
    """
    rows = conn.execute("""
        WITH ranked AS (
            SELECT symbol, close, volume, date_ts,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date_ts DESC) AS rn
            FROM daily_ohlcv
            WHERE close IS NOT NULL AND close > 0
        ),
        summary AS (
            SELECT
                symbol,
                MAX(CASE WHEN rn = 1   THEN close END)   AS price_now,
                MAX(CASE WHEN rn = 2   THEN close END)   AS price_prev,
                MAX(CASE WHEN rn = 1   THEN date_ts END) AS latest_ts,
                MAX(CASE WHEN rn <= 252 THEN close END)  AS high_52w,
                MIN(CASE WHEN rn <= 252 THEN close END)  AS low_52w,
                MAX(CASE WHEN rn <= 132 THEN close END)  AS high_6m,
                MAX(CASE WHEN rn <= 66  THEN close END)  AS high_3m,
                AVG(CASE WHEN rn <= 50  THEN close END)  AS sma50,
                AVG(CASE WHEN rn >= 2 AND rn <= 51
                         THEN close END)                 AS sma50_prev,
                AVG(CASE WHEN rn <= 200 THEN close END)  AS sma200,
                AVG(CASE WHEN rn <= 20 AND volume > 0
                         THEN CAST(volume AS REAL) END)  AS avg_vol_20d,
                MAX(CASE WHEN rn = 1
                         THEN CAST(volume AS REAL) END)  AS vol_latest,
                COUNT(*) AS data_days
            FROM ranked
            WHERE rn <= 252
            GROUP BY symbol
            HAVING price_now IS NOT NULL
        )
        SELECT s.*, sym.name, sym.sector
        FROM summary s
        JOIN symbols sym ON s.symbol = sym.symbol
        WHERE sym.is_debt = 0 AND sym.is_etf = 0
          AND s.data_days  >= 50
          AND s.avg_vol_20d >= ?
    """, (min_avg_vol,)).fetchall()
    return [dict(r) for r in rows]


def get_recent_ohlcv_bulk(conn, days: int = 30,
                          min_avg_vol: int = 50000) -> dict[str, list[dict]]:
    """
    Returns {symbol: [{date_ts, close, volume}, ...]} for all liquid stocks,
    most-recent `days` trading sessions, ordered date ASC.
    Filtered to symbols whose 20-day avg volume meets the threshold.
    """
    rows = conn.execute("""
        WITH ranked AS (
            SELECT symbol, close, volume, date_ts,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date_ts DESC) AS rn
            FROM daily_ohlcv
            WHERE close IS NOT NULL AND close > 0 AND volume > 0
        ),
        avgs AS (
            SELECT symbol,
                   AVG(CAST(volume AS REAL)) AS avg_vol
            FROM ranked
            WHERE rn <= 20
            GROUP BY symbol
            HAVING avg_vol >= ?
        )
        SELECT r.symbol, r.close, r.volume, r.date_ts
        FROM ranked r
        JOIN avgs a ON r.symbol = a.symbol
        WHERE r.rn <= ?
        ORDER BY r.symbol, r.date_ts ASC
    """, (min_avg_vol, days)).fetchall()

    result: dict[str, list[dict]] = {}
    for r in rows:
        sym = r["symbol"]
        if sym not in result:
            result[sym] = []
        result[sym].append({
            "date_ts": r["date_ts"],
            "close":   r["close"],
            "volume":  r["volume"],
        })
    return result


def get_all_fundamentals_bulk(conn) -> list[dict]:
    """Return all fundamentals rows joined with symbol metadata."""
    rows = conn.execute("""
        SELECT f.*, s.name, s.sector
        FROM fundamentals f
        JOIN symbols s ON f.symbol = s.symbol
        WHERE s.is_debt = 0 AND s.is_etf = 0
    """).fetchall()
    return [dict(r) for r in rows]


def get_payouts_summary_bulk(conn) -> dict[str, list[dict]]:
    """Return {symbol: [cash_payout_records DESC]} for all symbols with payout data."""
    rows = conn.execute("""
        SELECT symbol, period_end, amount_pct, payout_type, announced_ts
        FROM payouts
        WHERE payout_type = 'cash'
        ORDER BY symbol, announced_ts DESC
    """).fetchall()
    result: dict[str, list[dict]] = {}
    for r in rows:
        sym = r["symbol"]
        if sym not in result:
            result[sym] = []
        result[sym].append(dict(r))
    return result


def get_integrity_stats(conn) -> dict:
    """Aggregate statistics for data_integrity_report — single connection pass."""
    import time as _time
    now_ts       = int(_time.time())
    stale_cutoff = now_ts - 7 * 86400

    total_equity = conn.execute(
        "SELECT COUNT(*) FROM symbols WHERE is_debt=0 AND is_etf=0"
    ).fetchone()[0]

    ohlcv_stats = conn.execute("""
        SELECT d.symbol,
               COUNT(*)     AS cnt,
               MAX(d.date_ts) AS latest_ts
        FROM daily_ohlcv d
        JOIN symbols s ON d.symbol = s.symbol
        WHERE s.is_debt = 0 AND s.is_etf = 0
        GROUP BY d.symbol
    """).fetchall()

    fund_covered = conn.execute(
        "SELECT COUNT(*) FROM fundamentals WHERE pe IS NOT NULL OR eps IS NOT NULL"
    ).fetchone()[0]

    no_sector = conn.execute("""
        SELECT symbol FROM symbols
        WHERE (sector IS NULL OR sector = '') AND is_debt=0 AND is_etf=0
    """).fetchall()

    payout_coverage = conn.execute(
        "SELECT COUNT(DISTINCT symbol) FROM payouts WHERE payout_type='cash'"
    ).fetchone()[0]

    all_equity_syms = {
        r["symbol"] for r in
        conn.execute("SELECT symbol FROM symbols WHERE is_debt=0 AND is_etf=0").fetchall()
    }

    ohlcv_map = {r["symbol"]: {"cnt": r["cnt"], "latest_ts": r["latest_ts"]}
                 for r in ohlcv_stats}

    return {
        "total_equity":      total_equity,
        "ohlcv_map":         ohlcv_map,
        "fund_covered":      fund_covered,
        "no_sector_syms":    [r["symbol"] for r in no_sector],
        "payout_coverage":   payout_coverage,
        "all_equity_syms":   all_equity_syms,
        "stale_cutoff":      stale_cutoff,
    }
