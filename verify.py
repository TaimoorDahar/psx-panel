"""
Data quality checker for PSX Panel.
Runnable standalone:  python3 verify.py
Also imported by the MCP server and dashboard API.
"""
from __future__ import annotations

import random
import sys
import time
from datetime import datetime, timedelta, date
from pathlib import Path

import pytz

# Allow running from project root without installing the package
sys.path.insert(0, str(Path(__file__).parent))
import database as db
import collector

PKT = pytz.timezone("Asia/Karachi")
MISMATCH_THRESHOLD = 0.005   # 0.5 %
STALE_MINUTES      = 5


# ── helpers ───────────────────────────────────────────────────────────────────

def _pct_diff(a: float, b: float) -> float:
    """Absolute percentage difference between a and b."""
    if not a or not b:
        return 0.0
    return abs(a - b) / ((abs(a) + abs(b)) / 2)


def _trading_days_in_range(start: date, end: date) -> set[date]:
    """Return the set of Mon–Fri dates between start and end inclusive."""
    days: set[date] = set()
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.add(cur)
        cur += timedelta(days=1)
    return days


# ── Check 1: price freshness ──────────────────────────────────────────────────

def check_price_freshness(n: int = 10) -> dict:
    """
    Pick n random symbols from the latest snapshot, re-fetch live prices,
    and report any mismatch beyond MISMATCH_THRESHOLD.
    """
    with db.get_db() as conn:
        stored = db.get_latest_market(conn)

    if not stored:
        return {
            "status": "yellow",
            "message": "No stored market data found",
            "mismatches": [],
            "checked": 0,
        }

    sample = random.sample(stored, min(n, len(stored)))
    stored_map = {r["symbol"]: r["current"] for r in sample}

    # Re-fetch live prices
    live_rows = collector.fetch_market_watch()
    live_map  = {r["symbol"]: r["current"] for r in live_rows}

    mismatches = []
    checked    = 0
    for sym, stored_price in stored_map.items():
        live_price = live_map.get(sym)
        if live_price is None:
            continue
        checked += 1
        diff = _pct_diff(stored_price, live_price)
        if diff > MISMATCH_THRESHOLD:
            mismatches.append({
                "symbol":       sym,
                "stored":       stored_price,
                "live":         live_price,
                "diff_pct":     round(diff * 100, 3),
            })

    status = "red" if len(mismatches) > 2 else ("yellow" if mismatches else "green")
    return {
        "status":     status,
        "checked":    checked,
        "mismatches": mismatches,
        "message":    (
            f"{len(mismatches)} mismatch(es) in {checked} symbols checked"
            if mismatches else
            f"All {checked} spot-checked symbols match live prices"
        ),
    }


# ── Check 2: history completeness ────────────────────────────────────────────

def check_history_completeness(symbols: list[str] | None = None) -> dict:
    """
    For each symbol in *symbols* (defaults to watchlist + seed list),
    report how many days of daily_ohlcv exist and flag gaps > 7 calendar days.
    """
    with db.get_db() as conn:
        watchlist = db.get_watchlist(conn)

    default_syms = ["KSE100", "HBL", "OGDC", "LUCK", "PSO",
                    "MCB",    "UBL", "MARI", "EFERT", "FFC"]
    check_syms = list(dict.fromkeys((symbols or []) + watchlist + default_syms))[:20]

    results   = []
    any_issue = False

    with db.get_db() as conn:
        for sym in check_syms:
            rows = conn.execute("""
                SELECT date_ts FROM daily_ohlcv
                WHERE symbol = ?
                ORDER BY date_ts ASC
            """, (sym,)).fetchall()

            if not rows:
                results.append({
                    "symbol":  sym,
                    "records": 0,
                    "from":    None,
                    "to":      None,
                    "gaps":    [],
                    "status":  "red",
                    "note":    "No history found",
                })
                any_issue = True
                continue

            timestamps = [r[0] for r in rows]
            dates      = [date.fromtimestamp(t) for t in timestamps]
            gaps       = []

            for i in range(1, len(dates)):
                gap_days = (dates[i] - dates[i - 1]).days
                if gap_days > 7:          # more than a long weekend / holiday
                    gaps.append({
                        "from": dates[i - 1].isoformat(),
                        "to":   dates[i].isoformat(),
                        "days": gap_days,
                    })

            status = "yellow" if gaps else "green"
            if gaps:
                any_issue = True

            results.append({
                "symbol":  sym,
                "records": len(rows),
                "from":    dates[0].isoformat(),
                "to":      dates[-1].isoformat(),
                "gaps":    gaps,
                "status":  status,
                "note":    f"{len(gaps)} gap(s) detected" if gaps else "Complete",
            })

    overall = "yellow" if any_issue else "green"
    return {
        "status":  overall,
        "symbols": results,
        "message": (
            "Some symbols have history gaps"
            if any_issue else
            f"History looks complete for all {len(results)} checked symbols"
        ),
    }


# ── Check 3: stale data ───────────────────────────────────────────────────────

def check_stale_data() -> dict:
    """
    During market hours: warn if the newest snapshot is older than STALE_MINUTES.
    Outside market hours: just report when the last snapshot was.
    """
    status_str = collector.market_status()

    with db.get_db() as conn:
        latest_ts = db.latest_snapshot_ts(conn)

    now = int(time.time())

    if latest_ts is None:
        return {
            "status":  "red",
            "message": "No market snapshots in database at all",
            "age_seconds": None,
        }

    age_s   = now - latest_ts
    age_min = age_s / 60
    last_dt = datetime.fromtimestamp(latest_ts, tz=PKT).strftime("%Y-%m-%d %H:%M:%S PKT")

    if status_str == "open":
        if age_min > STALE_MINUTES:
            return {
                "status":  "red",
                "message": f"STALE: last snapshot {age_min:.1f} min ago ({last_dt})",
                "age_seconds": age_s,
            }
        return {
            "status":  "green",
            "message": f"Fresh: last snapshot {age_min:.1f} min ago ({last_dt})",
            "age_seconds": age_s,
        }

    # Market closed
    return {
        "status":  "green",
        "message": f"Market {status_str}. Last snapshot: {last_dt}",
        "age_seconds": age_s,
    }


# ── Aggregate ─────────────────────────────────────────────────────────────────

def run_all(quick: bool = False) -> dict:
    """
    Run all three checks and return a consolidated report.
    quick=True skips the live re-fetch (price freshness) to save time.
    """
    freshness   = check_price_freshness() if not quick else {
        "status": "green", "message": "Skipped (quick mode)", "checked": 0, "mismatches": []
    }
    completeness = check_history_completeness()
    stale        = check_stale_data()

    severity = {"green": 0, "yellow": 1, "red": 2}
    worst = max(
        severity[freshness["status"]],
        severity[completeness["status"]],
        severity[stale["status"]],
    )
    overall = ["green", "yellow", "red"][worst]

    return {
        "overall":           overall,
        "market_status":     collector.market_status(),
        "checked_at":        datetime.now(PKT).strftime("%Y-%m-%d %H:%M:%S PKT"),
        "price_freshness":   freshness,
        "history":           completeness,
        "stale":             stale,
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import json
    quick = "--quick" in sys.argv
    print("Running PSX data quality checks…\n")
    report = run_all(quick=quick)
    print(json.dumps(report, indent=2))
    colour = {"green": "✅", "yellow": "⚠️", "red": "❌"}
    print(f"\nOverall health: {colour[report['overall']]} {report['overall'].upper()}")
