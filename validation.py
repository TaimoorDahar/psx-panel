"""
Validation gate for PSX scrape results.

Every scrape result passes through validate_*() before any DB write.

If validation fails:
  - The bad data is NOT written to the DB
  - The previous good data remains intact
  - The caller logs a greppable warning and records a health failure

Usage:
    valid, reason = validate_market_watch(new_rows, prev_price_map)
    if not valid:
        log.warning("SCRAPE REJECTED market_watch: %s", reason)
        db.record_scrape_failure(conn, "market_watch", reason)
        return
"""
from __future__ import annotations

import logging

from parsing import IX_MIN_ROWS, MW_MIN_ROWS, SC_MIN_ROWS

log = logging.getLogger("psx.validation")

# ── Configurable bounds ───────────────────────────────────────────────────────

# Single-poll price move beyond this fraction is suspicious for an isolated symbol
SINGLE_POLL_THRESHOLD = 0.40      # 40%

# A symbol's move is "corroborated" when this fraction of all symbols also moved large
MARKET_WIDE_FRACTION  = 0.10      # 10% of symbols must move

# "Large" move for the corroboration check
MARKET_WIDE_MOVE_MIN  = 0.10      # >10% counts as "large" for corroboration

# More than this fraction of symbols with zero price → reject entire scrape
ZERO_PRICE_MAX_FRAC   = 0.05      # 5%


# ── Corroboration helper ──────────────────────────────────────────────────────

def _is_market_wide_event(
    new_rows: list[dict],
    prev_map: dict[str, float],
) -> bool:
    """
    Return True when ≥ MARKET_WIDE_FRACTION of symbols are moving
    > MARKET_WIDE_MOVE_MIN relative to their previous price.
    Indicates a genuine broad market event rather than a parse error.
    """
    if not prev_map:
        return False
    moved, compared = 0, 0
    for row in new_rows:
        sym  = row.get("symbol", "")
        prev = prev_map.get(sym)
        new  = row.get("current")
        if not prev or not new:
            continue
        compared += 1
        if abs(new - prev) / prev > MARKET_WIDE_MOVE_MIN:
            moved += 1
    if compared == 0:
        return False
    return (moved / compared) >= MARKET_WIDE_FRACTION


# ── Validators ────────────────────────────────────────────────────────────────

def validate_market_watch(
    rows: list[dict],
    prev_map: dict[str, float],
    threshold: float = SINGLE_POLL_THRESHOLD,
) -> tuple[bool, str]:
    """
    Return (True, "") if rows are safe to write to the DB.
    Return (False, reason) if the scrape should be rejected and old data kept.

    Args:
      rows:      parsed market-watch rows from parsing.parse_market_watch()
      prev_map:  {symbol: current_price} from the previous successful snapshot
      threshold: max allowed single-poll fractional price move before corroboration check
    """
    # 1. Structural: minimum row count
    if len(rows) < MW_MIN_ROWS:
        return False, (
            f"Row count {len(rows)} < minimum {MW_MIN_ROWS} "
            "(likely page-structure change or empty/partial response)"
        )

    # 2. Zero-price check
    zero_count = sum(1 for r in rows if not r.get("current"))
    zero_frac  = zero_count / len(rows)
    if zero_frac > ZERO_PRICE_MAX_FRAC:
        return False, (
            f"{zero_count}/{len(rows)} symbols have zero current price "
            f"({zero_frac:.1%} exceeds {ZERO_PRICE_MAX_FRAC:.0%} threshold)"
        )

    # 3. Per-symbol price bounds vs previous snapshot
    if prev_map:
        broad_event = _is_market_wide_event(rows, prev_map)
        outliers: list[tuple[str, float, float, float]] = []

        for row in rows:
            sym  = row.get("symbol", "")
            prev = prev_map.get(sym)
            new  = row.get("current")
            if not prev or not new:
                continue
            move = abs(new - prev) / prev
            if move > threshold:
                outliers.append((sym, prev, new, move))

        if outliers and not broad_event:
            sample = ", ".join(
                f"{s}({p:.2f}→{n:.2f}, {m:.0%})"
                for s, p, n, m in outliers[:3]
            )
            return False, (
                f"{len(outliers)} symbol(s) with >{threshold:.0%} single-poll price move "
                f"not corroborated by market-wide event: {sample}"
            )

    return True, ""


def validate_indices(rows: list[dict]) -> tuple[bool, str]:
    """Validate /indices/ scrape output."""
    if len(rows) < IX_MIN_ROWS:
        return False, f"Only {len(rows)} index rows (expected ≥ {IX_MIN_ROWS})"
    if all(not r.get("value") for r in rows):
        return False, "All index values are zero or missing"
    return True, ""


def validate_screener(rows: list[dict]) -> tuple[bool, str]:
    """Validate /screener scrape output."""
    if len(rows) < SC_MIN_ROWS:
        return False, f"Only {len(rows)} screener rows (expected ≥ {SC_MIN_ROWS})"
    return True, ""
