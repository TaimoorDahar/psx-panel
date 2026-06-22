#!/usr/bin/env python3
"""
One-time historical OHLCV backfill for all PSX symbols.
Resumes from where it left off if interrupted.

Usage:
    python3 backfill.py            # full run
    python3 backfill.py --status   # show progress without running
    python3 backfill.py --reset    # clear status table and restart from scratch
"""
from __future__ import annotations

import random
import signal
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pytz

sys.path.insert(0, str(Path(__file__).parent))
import database as db
import collector as col

# ── tunables ──────────────────────────────────────────────────────────────────
SKIP_IF_ROWS_GTE      = 200   # skip symbols already lazily-loaded
MAX_CONSECUTIVE_FAILS = 5     # abort the run if blocking is suspected
RETRY_BACKOFF_S       = 30    # wait before the single retry
MIN_DELAY_S           = 2.0   # polite request gap
MAX_DELAY_S           = 3.0
PKT                   = pytz.timezone("Asia/Karachi")

# ── helpers ───────────────────────────────────────────────────────────────────

_abort = False          # set to True by signal handler


def _handle_signal(sig, frame):
    global _abort
    _abort = True
    print("\n\n[!] Interrupted — saving progress. Re-run to resume.")
    _set_flag(False)
    sys.exit(0)


signal.signal(signal.SIGINT,  _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


def _set_flag(running: bool):
    try:
        with db.get_db() as conn:
            db.set_config(conn, "backfill_running", "1" if running else "0")
    except Exception:
        pass


def _ensure_schema():
    db.init_db()   # creates backfill_status + config tables via _SCHEMA


def _load_plan() -> tuple[list[str], list[str], set[str]]:
    """
    Returns:
        to_skip   – symbols to mark 'skipped' (already have substantial history)
        to_fetch  – symbols to actually request from PSX
        done_set  – symbols already recorded as done/skipped/no_data
    """
    with db.get_db() as conn:
        all_syms = [
            r[0] for r in conn.execute(
                "SELECT symbol FROM symbols ORDER BY symbol"
            ).fetchall()
        ]
        debt_syms = {
            r[0] for r in conn.execute(
                "SELECT symbol FROM symbols WHERE is_debt = 1"
            ).fetchall()
        }
        done_set = {
            r[0] for r in conn.execute(
                "SELECT symbol FROM backfill_status "
                "WHERE status IN ('done','skipped','no_data')"
            ).fetchall()
        }
        rich_set = {
            r[0] for r in conn.execute(
                "SELECT symbol FROM daily_ohlcv "
                "GROUP BY symbol HAVING COUNT(*) >= ?",
                (SKIP_IF_ROWS_GTE,),
            ).fetchall()
        }

    to_skip:  list[str] = []
    to_fetch: list[str] = []

    for sym in all_syms:
        if sym in done_set:
            continue
        if sym in debt_syms:
            to_skip.append(sym)          # debt instruments have no price data
        elif sym in rich_set:
            to_skip.append(sym)          # already lazily loaded
        else:
            to_fetch.append(sym)

    return to_skip, to_fetch, done_set


def _mark_skipped_bulk(symbols: list[str]):
    ts = int(time.time())
    with db.get_db() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO backfill_status"
            "(symbol, status, rows_saved, attempted_at) VALUES(?, 'skipped', 0, ?)",
            [(s, ts) for s in symbols],
        )


# ── status command ────────────────────────────────────────────────────────────

def show_status():
    _ensure_schema()
    with db.get_db() as conn:
        total     = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        by_status = conn.execute(
            "SELECT status, COUNT(*) FROM backfill_status GROUP BY status"
        ).fetchall()
        rows      = conn.execute("SELECT COUNT(*) FROM daily_ohlcv").fetchone()[0]
        ma200     = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT symbol FROM daily_ohlcv GROUP BY symbol HAVING COUNT(*) >= 200"
            ")"
        ).fetchone()[0]

    counts = {r[0]: r[1] for r in by_status}
    done   = counts.get("done", 0) + counts.get("skipped", 0) + counts.get("no_data", 0)
    failed = counts.get("failed", 0)
    pct    = done / total * 100 if total else 0

    print(f"Backfill status — {datetime.now(PKT).strftime('%Y-%m-%d %H:%M PKT')}")
    print(f"  Total symbols : {total:,}")
    print(f"  Done/skipped  : {done:,}  ({pct:.1f}%)")
    print(f"  Failed        : {failed:,}")
    print(f"  Remaining     : {total - done - failed:,}")
    print(f"  OHLCV rows    : {rows:,}")
    print(f"  MA-200 ready  : {ma200:,} symbols")
    if counts:
        print(f"\n  By status: {dict(counts)}")


# ── main backfill loop ────────────────────────────────────────────────────────

def run():
    _ensure_schema()

    if "--status" in sys.argv:
        show_status()
        return

    if "--reset" in sys.argv:
        with db.get_db() as conn:
            conn.execute("DELETE FROM backfill_status")
        print("Status table cleared. Run again without --reset to start fresh.")
        return

    to_skip, to_fetch, done_set = _load_plan()

    total_syms  = sum(1 for _ in open.__class__.__mro__)   # placeholder
    with db.get_db() as conn:
        total_syms = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    already_done = len(done_set)

    print(f"PSX Historical Backfill — {datetime.now(PKT).strftime('%Y-%m-%d %H:%M PKT')}")
    print(f"  Total symbols : {total_syms:,}")
    print(f"  Already done  : {already_done:,}")
    print(f"  To skip (debt/rich): {len(to_skip):,}")
    print(f"  To fetch      : {len(to_fetch):,}")
    est_min = len(to_fetch) * ((MIN_DELAY_S + MAX_DELAY_S) / 2 + 1) / 60
    print(f"  Est. time     : ~{est_min:.0f} min")
    print()

    # Bulk-mark skips
    if to_skip:
        _mark_skipped_bulk(to_skip)
        already_done += len(to_skip)
        print(f"  Marked {len(to_skip):,} symbols as skipped (debt/already loaded)")
        print()

    if not to_fetch:
        print("Nothing left to fetch — backfill is complete.")
        show_status()
        return

    _set_flag(True)
    print("Starting fetch loop (Ctrl+C saves progress and exits)…\n")

    consecutive_fails = 0
    session_ok        = 0
    session_fail      = 0
    log_file          = Path(__file__).parent / "backfill.log"

    with open(log_file, "a") as lf:
        lf.write(f"\n=== Run started {datetime.now(PKT).isoformat()} ===\n")

        for idx, sym in enumerate(to_fetch):
            if _abort:
                break

            position   = already_done + idx + 1
            pct        = position / total_syms * 100

            # ── fetch with one retry ──────────────────────────────────────
            records = None
            for attempt in range(2):
                records = col.fetch_timeseries_eod(sym)
                if records is not None and len(records) > 0:
                    break
                if records is not None and len(records) == 0:
                    break          # legitimate empty response — no point retrying
                # None means a network/parse error
                if attempt == 0:
                    print(
                        f"\r  {position}/{total_syms} ({pct:.1f}%) — "
                        f"{sym}: fetch error, retrying in {RETRY_BACKOFF_S}s…" + " " * 10,
                        end="", flush=True,
                    )
                    time.sleep(RETRY_BACKOFF_S)

            # ── process result ────────────────────────────────────────────
            if records is None:
                # Still None after retry — genuine failure
                consecutive_fails += 1
                session_fail      += 1
                status_str = "failed"
                row_count  = 0
                err_msg    = "no response after retry"
                line       = (
                    f"  {position}/{total_syms} ({pct:.1f}%) — "
                    f"{sym}: FAILED  (consecutive={consecutive_fails})"
                )
                with db.get_db() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO backfill_status"
                        "(symbol, status, rows_saved, attempted_at, error) "
                        "VALUES(?,?,?,?,?)",
                        (sym, status_str, 0, int(time.time()), err_msg),
                    )
                print(f"\r{line}" + " " * 10, flush=True)
                lf.write(line + "\n")

                if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
                    msg = (
                        f"\nABORTING: {MAX_CONSECUTIVE_FAILS} consecutive failures — "
                        "PSX may be blocking requests."
                    )
                    print(msg)
                    lf.write(msg + "\n")
                    _set_flag(False)
                    return

            elif len(records) == 0:
                # Symbol exists but has no price history (ETF launch pending, etc.)
                consecutive_fails = 0
                session_ok       += 1
                with db.get_db() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO backfill_status"
                        "(symbol, status, rows_saved, attempted_at) VALUES(?,?,?,?)",
                        (sym, "no_data", 0, int(time.time())),
                    )
                print(
                    f"\r  {position}/{total_syms} ({pct:.1f}%) — {sym}: no data" + " " * 20,
                    end="", flush=True,
                )

            else:
                consecutive_fails = 0
                session_ok       += 1
                with db.get_db() as conn:
                    db.upsert_daily_ohlcv(conn, sym, records)
                    conn.execute(
                        "INSERT OR REPLACE INTO backfill_status"
                        "(symbol, status, rows_saved, attempted_at) VALUES(?,?,?,?)",
                        (sym, "done", len(records), int(time.time())),
                    )
                line = (
                    f"  {position}/{total_syms} ({pct:.1f}%) — "
                    f"{sym}: {len(records):,} rows"
                )
                print(f"\r{line}" + " " * 10, end="", flush=True)
                lf.write(line + "\n")

            # ── polite delay ──────────────────────────────────────────────
            if idx < len(to_fetch) - 1 and not _abort:
                time.sleep(random.uniform(MIN_DELAY_S, MAX_DELAY_S))

    _set_flag(False)
    print(f"\n\nDone.  Fetched OK: {session_ok}  Failed: {session_fail}")
    print(f"Log: {log_file}")
    print()
    show_status()


if __name__ == "__main__":
    run()
