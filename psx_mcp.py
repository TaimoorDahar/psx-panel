"""
PSX MCP Server — exposes PSX Panel data as tools for Claude Code.
Run: python3 psx_mcp.py
Register in ~/.claude.json under mcpServers.
"""
from __future__ import annotations

import sys
import time
from datetime import date, datetime
from itertools import groupby
from pathlib import Path

import numpy as np
import pandas as pd
import pytz

sys.path.insert(0, str(Path(__file__).parent))

import collector
import database as db
import indicators as ind
import verify
from fastmcp import FastMCP

mcp = FastMCP("PSX Panel", instructions=(
    "Tools for Pakistan Stock Exchange data. "
    "Prices are in PKR. Market hours are 09:15–15:30 PKT (UTC+5), Mon–Fri."
))

PKT = pytz.timezone("Asia/Karachi")


# ── Freshness helper ──────────────────────────────────────────────────────────

def _stamp(data: dict, snap_ts: int | None = None) -> dict:
    """
    Attach as_of (ISO 8601 PKT), market_status, is_stale to every tool response.

    is_stale is True when:
      - snap_ts is None (no data ever collected)
      - market is open AND data is older than 3 minutes
    """
    now = datetime.now(PKT)
    raw = collector.market_status()
    status = "pre_open" if raw == "pre" else raw

    if snap_ts is None:
        is_stale = True
    elif raw == "open":
        is_stale = (time.time() - snap_ts) > 180
    else:
        is_stale = False

    data["as_of"] = now.isoformat()
    data["market_status"] = status
    data["is_stale"] = is_stale
    return data


# ── Label helpers ─────────────────────────────────────────────────────────────

def _rsi_state(v: float) -> str:
    return "oversold" if v < 30 else "overbought" if v > 70 else "neutral"


def _vol_label(ratio: float) -> str:
    if ratio >= 3.0:  return "unusual"
    if ratio >= 1.5:  return "elevated"
    if ratio >= 0.5:  return "normal"
    return "low"


def _dir(pct: float) -> str:
    return "up" if pct > 0.5 else "down" if pct < -0.5 else "flat"


def _bb_pos(price: float, upper: float, mid: float, lower: float) -> str:
    if price > upper:              return "outside_upper"
    if price < lower:              return "outside_lower"
    if price >= (mid + upper) / 2: return "upper"
    if price <= (lower + mid) / 2: return "lower"
    return "mid"


def _macd_state(hist_series: pd.Series) -> str:
    """
    bullish/bearish based on MACD histogram sign.
    neutral when the histogram crossed zero in the last bar (transition zone).
    """
    vals = hist_series.dropna()
    if len(vals) < 2:
        return "bullish" if (len(vals) == 1 and float(vals.iloc[-1]) > 0) else "bearish"
    prev, curr = float(vals.iloc[-2]), float(vals.iloc[-1])
    if prev * curr < 0:
        return "neutral"
    return "bullish" if curr > 0 else "bearish"


# ── Core tool: get_stock_brief ────────────────────────────────────────────────

@mcp.tool()
def get_stock_brief(symbol: str) -> dict:
    """
    Single-call compact summary of a PSX-listed stock — enough for Claude to
    reason without any follow-up calls.

    Returns identity, live price, 52-week range context, 5/20-day trend,
    volume vs 20-day average, and labeled technical indicators.

    Contract: any field that cannot be computed is returned as null (never 0).
    A human-readable explanation is added to caveats[].

    Args:
      symbol: PSX ticker, e.g. "HBL", "OGDC", "LUCK"
    """
    symbol  = symbol.upper().strip()
    caveats: list[str] = []

    with db.get_db() as conn:
        market  = db.get_latest_market(conn)
        info    = db.get_symbol_info(conn, symbol)
        snap_ts = db.latest_snapshot_ts(conn)
        hist    = db.get_daily_ohlcv(conn, symbol, 260)

    snap = next((r for r in market if r["symbol"] == symbol), None)

    if snap is None and info is None:
        return _stamp({"error": f"Symbol '{symbol}' not found"}, None)

    # Warn about instrument type
    if info and info.get("is_etf"):
        caveats.append("ETF — intraday snapshot may be absent from market-watch feed")
    if info and info.get("is_debt"):
        caveats.append("Debt instrument — price data limited")

    if snap is None:
        caveats.append("No live snapshot for this symbol — history-derived values only")

    # ── Price block ────────────────────────────────────────────────────────
    last_p   = snap["current"]    if snap else None
    prev_c   = snap["ldcp"]       if snap else None
    ch_abs   = snap["change"]     if snap else None
    ch_pct   = snap["change_pct"] if snap else None
    day_high = snap["high"]       if snap else None
    day_low  = snap["low"]        if snap else None

    # Treat 0 as missing for prices (PSX scraper defaults to 0.0 on parse failure)
    price = {
        "last":       round(last_p,   2) if last_p               else None,
        "prev_close": round(prev_c,   2) if prev_c               else None,
        "change_abs": round(ch_abs,   2) if ch_abs  is not None  else None,
        "change_pct": round(ch_pct,   4) if ch_pct  is not None  else None,
        "day_high":   round(day_high, 2) if day_high              else None,
        "day_low":    round(day_low,  2) if day_low               else None,
    }

    # Current price for calculations: prefer live snapshot, fall back to last EOD
    cur    = last_p or (float(hist[-1]["close"]) if hist else None)
    closes = pd.Series([r["close"] for r in hist], dtype=float) if hist else pd.Series([], dtype=float)
    vols   = [r["volume"] or 0 for r in hist]
    n      = len(closes)

    # ── 52-week range ──────────────────────────────────────────────────────
    range_52w: dict = {
        "high": None, "low": None,
        "position_pct": None, "pct_to_high": None, "pct_from_low": None,
    }
    if n >= 20:
        window  = closes.iloc[-min(252, n):]
        h52     = float(window.max())
        l52     = float(window.min())
        range_52w["high"] = round(h52, 2)
        range_52w["low"]  = round(l52, 2)
        if cur and (h52 - l52) > 0:
            range_52w["position_pct"] = round((cur - l52) / (h52 - l52) * 100, 1)
            range_52w["pct_to_high"]  = round((h52 - cur) / cur * 100, 2)
            range_52w["pct_from_low"] = round((cur - l52) / l52 * 100, 2)
        elif h52 == l52:
            caveats.append("52w high equals low — price has not moved in the available window")
    else:
        caveats.append(f"52w range unavailable ({n} days of history; need ≥ 20)")

    # ── Trend ──────────────────────────────────────────────────────────────
    trend: dict = {"d5_pct": None, "d5_dir": None, "d20_pct": None, "d20_dir": None}
    if cur is None:
        caveats.append("Trend unavailable — no current price")
    else:
        if n >= 5:
            # closes.iloc[-5] = EOD close 5 trading sessions back
            c5  = float(closes.iloc[-5])
            p5  = (cur - c5) / c5 * 100 if c5 else None
            if p5 is not None:
                trend["d5_pct"] = round(p5, 2)
                trend["d5_dir"] = _dir(p5)
        else:
            caveats.append(f"5d trend unavailable ({n} days of history)")

        if n >= 20:
            c20 = float(closes.iloc[-20])
            p20 = (cur - c20) / c20 * 100 if c20 else None
            if p20 is not None:
                trend["d20_pct"] = round(p20, 2)
                trend["d20_dir"] = _dir(p20)
        else:
            caveats.append(f"20d trend unavailable ({n} days of history)")

    # ── Volume ─────────────────────────────────────────────────────────────
    today_vol = snap["volume"] if snap else None
    volume: dict = {"today": None, "avg_20d": None, "ratio": None, "label": None}

    if today_vol is None:
        caveats.append("Volume unavailable — no live snapshot")
    else:
        volume["today"] = today_vol
        if n >= 20:
            nonzero = [v for v in vols[-20:] if v]
            if nonzero:
                avg20            = float(np.mean(nonzero))
                ratio            = today_vol / avg20
                volume["avg_20d"] = round(avg20, 0)
                volume["ratio"]   = round(ratio, 2)
                volume["label"]   = _vol_label(ratio)
                if ratio < 0.3:
                    caveats.append(f"Very thin volume today ({ratio:.1f}× 20d avg) — treat price moves cautiously")
            else:
                caveats.append("No non-zero volume in 20d history — volume context unavailable")
        else:
            caveats.append(f"Volume ratio unavailable ({n} days of history; need ≥ 20)")

    # ── Indicators ─────────────────────────────────────────────────────────
    indicators: dict = {
        "rsi": None, "rsi_state": None,
        "macd_state": None,
        "vs_sma20": None, "vs_sma50": None,
        "bollinger": None,
    }

    if cur is None:
        caveats.append("Indicators unavailable — no current price")
    elif n < 26:
        caveats.append(f"Indicators unavailable ({n} days of history; need ≥ 26 for MACD)")
    else:
        # RSI (needs ≥ 14, but we're already past 26 so always compute)
        rsi_s   = ind.compute_rsi(closes)
        rsi_val = float(rsi_s.iloc[-1])
        if not np.isnan(rsi_val):
            indicators["rsi"]       = round(rsi_val, 2)
            indicators["rsi_state"] = _rsi_state(rsi_val)

        # MACD (needs 26 for slow EMA, 9 more for signal = 35 total for full warmup,
        # but EWM gives non-NaN values from bar 1 with adjust=False)
        _, _, hist_s = ind.compute_macd(closes)
        indicators["macd_state"] = _macd_state(hist_s)

        # SMA20
        if n >= 20:
            sma20 = float(ind.compute_sma(closes, 20).iloc[-1])
            if not np.isnan(sma20):
                indicators["vs_sma20"] = "above" if cur > sma20 else "below"

        # SMA50
        if n >= 50:
            sma50 = float(ind.compute_sma(closes, 50).iloc[-1])
            if not np.isnan(sma50):
                indicators["vs_sma50"] = "above" if cur > sma50 else "below"
        else:
            caveats.append(f"SMA50 unavailable ({n} days; need 50)")

        # Bollinger Bands (20-period)
        if n >= 20:
            bu, bm, bl = ind.compute_bb(closes)
            u, m, l = float(bu.iloc[-1]), float(bm.iloc[-1]), float(bl.iloc[-1])
            if not any(np.isnan(x) for x in (u, m, l)):
                indicators["bollinger"] = _bb_pos(cur, u, m, l)

    # ── Phase 2 caveats: fundamentals + upcoming announcements ────────────────
    with db.get_db() as conn:
        fund = db.get_fundamentals(conn, symbol)
        today_midnight_ts = int(datetime.now(PKT).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp())
        week_ts = today_midnight_ts + 7 * 86400
        upcoming = db.get_upcoming_announcements(conn, symbol, today_midnight_ts)

    if fund:
        if fund.get("dividend_yield_pct") and fund["dividend_yield_pct"] >= 5.0:
            caveats.append(
                f"Dividend yield {fund['dividend_yield_pct']:.2f}% (TTM, from screener)"
            )
        if fund.get("pe"):
            caveats.append(f"P/E {fund['pe']:.2f} (TTM)")
    else:
        caveats.append("Fundamentals unavailable — call get_fundamentals() to fetch")

    for ann in upcoming:
        ann_date = date.fromtimestamp(ann["date_ts"])
        days_away = (ann_date - datetime.now(PKT).date()).days
        label = ann["ann_type"].replace("_", " ")
        if days_away == 0:
            caveats.append(f"Upcoming {label} today ({ann_date.isoformat()})")
        elif days_away > 0:
            caveats.append(f"Upcoming {label} in {days_away} days ({ann_date.isoformat()})")

    # Phase 3: propagate market_watch health into brief
    with db.get_db() as conn:
        mw_health = db.get_source_health(conn, "market_watch")

    feed_degraded = mw_health is not None and mw_health.get("consecutive_failures", 0) > 0
    if feed_degraded:
        last_ok_ts = mw_health.get("last_success_ts")
        ts_str = (
            datetime.fromtimestamp(last_ok_ts, PKT).strftime("%H:%M PKT")
            if last_ok_ts else "unknown"
        )
        caveats.append(f"Price feed degraded — last good data {ts_str}")

    result = _stamp({
        "symbol":     symbol,
        "name":       info["name"]   if info else None,
        "sector":     info["sector"] if info else None,
        "price":      price,
        "range_52w":  range_52w,
        "trend":      trend,
        "volume":     volume,
        "indicators": indicators,
        "caveats":    caveats,
    }, snap_ts)

    if feed_degraded:
        result["is_stale"] = True
    return result


# ── Phase 2 tools ────────────────────────────────────────────────────────────

@mcp.tool()
def get_fundamentals(symbol: str) -> dict:
    """
    Valuation and dividend data for a PSX-listed stock.

    Sources: PE, Dividend Yield, Market Cap from PSX screener; payout history
    from the company payouts page. Data is refreshed daily by the collector.
    Fetches on-demand if not yet in the database.

    Fields that cannot be computed return null, not 0.
    Amounts in 'payout_history.cash_total' are % of face value (typically PKR 10).

    Args:
      symbol: PSX ticker, e.g. "HBL", "OGDC", "LUCK"
    """
    symbol  = symbol.upper().strip()
    caveats: list[str] = []

    with db.get_db() as conn:
        fund     = db.get_fundamentals(conn, symbol)
        snap_ts  = db.latest_snapshot_ts(conn)

    # On-demand fetch if not in DB
    if fund is None:
        collector.refresh_fundamentals()
        with db.get_db() as conn:
            fund = db.get_fundamentals(conn, symbol)
        if fund is None:
            caveats.append("Symbol not found in screener — may be ETF/debt/suspended")

    # Payout history (per-symbol POST endpoint, fetch on demand if empty)
    with db.get_db() as conn:
        payouts = db.get_payouts(conn, symbol)

    if not payouts:
        collector.refresh_payouts(symbol)
        with db.get_db() as conn:
            payouts = db.get_payouts(conn, symbol)

    # Build dividend.last from the most recent payout record
    last_div = None
    if payouts:
        p     = payouts[0]  # most recent, already sorted DESC
        ex_dt = p.get("book_from")
        last_div = {
            "amount": p.get("amount_pct"),
            "type":   p.get("payout_type"),
            "ex_date": ex_dt,
        }

    # Group payouts by fiscal year (from period_end)
    from collections import defaultdict
    year_cash:  dict[int, float] = defaultdict(float)
    year_bonus: dict[int, float] = defaultdict(float)
    for p in payouts:
        pe = p.get("period_end") or ""
        yr = int(pe[:4]) if len(pe) >= 4 else None
        if yr is None:
            continue
        amt = p.get("amount_pct") or 0
        if p.get("payout_type") == "cash":
            year_cash[yr] += amt
        elif p.get("payout_type") == "bonus":
            year_bonus[yr] += amt

    payout_history = [
        {
            "year":       yr,
            "cash_total": round(year_cash[yr], 2) if yr in year_cash else None,
            "bonus_pct":  round(year_bonus[yr], 2) if yr in year_bonus else None,
        }
        for yr in sorted(set(list(year_cash) + list(year_bonus)), reverse=True)
    ]

    if payout_history:
        caveats.append(
            "Dividend amounts in payout_history are % of face value (typically PKR 10 per share)"
        )
    else:
        caveats.append("No payout history found for this symbol")

    if fund is None:
        fund = {}

    if fund.get("pb") is None:
        caveats.append("P/B not available from PSX public data")

    result = {
        "symbol": symbol,
        "valuation": {
            "pe":             fund.get("pe"),
            "pb":             fund.get("pb"),
            "eps":            fund.get("eps"),
            "market_cap_pkr_mn": fund.get("market_cap_pkr_mn"),
        },
        "dividend": {
            "unit":           "pct_of_face_value",
            "yield_pct":      fund.get("dividend_yield_pct"),
            "last":           last_div,
            "payout_history": payout_history,
        },
        "caveats": caveats,
    }
    return _stamp(result, snap_ts)


@mcp.tool()
def get_recent_announcements(symbol: str | None = None, days: int = 30) -> dict:
    """
    Recent and upcoming corporate announcements for a PSX symbol (or market-wide).

    Scraped from the PSX company page. Fetches on-demand if not yet in the DB.
    `is_upcoming` and `days_away` are computed against today's PKT date.
    Negative days_away means the event has already passed.

    Args:
      symbol: PSX ticker for company-specific results; omit for market-wide
      days:   look-back window in calendar days (default 30)
    """
    days   = max(1, min(365, days))
    symbol = symbol.upper().strip() if symbol else None

    now_pkt  = datetime.now(PKT)
    since_ts = int((now_pkt.timestamp())) - days * 86400

    with db.get_db() as conn:
        snap_ts = db.latest_snapshot_ts(conn)

    # On-demand fetch for symbol-specific queries
    if symbol:
        import scraper as _scraper
        if _scraper.is_company_stale(symbol):
            collector.fetch_company_announcements(symbol)  # delegates to scraper.scrape_company

    with db.get_db() as conn:
        rows = db.get_announcements(conn, symbol, since_ts)

    today_date = now_pkt.date()
    announcements = []
    for row in rows:
        ann_date  = date.fromtimestamp(row["date_ts"])
        days_away = (ann_date - today_date).days
        announcements.append({
            "symbol":      row["symbol"],
            "date":        ann_date.isoformat(),
            "type":        row["ann_type"],
            "title":       row["title"],
            "is_upcoming": days_away >= 0,
            "days_away":   days_away,
            "pdf_url":     row.get("pdf_url"),
            "doc_id":      row.get("doc_id"),
        })

    # is_stale = True only when no data at all (symbol asked but nothing found)
    data_stale = bool(symbol and not announcements)

    result = _stamp({
        "query":         {"symbol": symbol, "days": days},
        "announcements": announcements,
    }, snap_ts)
    if data_stale:
        result["is_stale"] = True
    return result


@mcp.tool()
def get_investor_flows(days: int = 30) -> dict:
    """
    Daily FIPI (foreign) and LIPI (local) net investor flows for the PSX market.
    Unit: USD_mn (millions of US dollars, net buy = positive).

    NOTE: PSX does not expose FIPI/LIPI via a public API or scrapable page.
    This tool returns empty data with is_stale=True until a data source
    is configured. Check caveats for details.

    Args:
      days: look-back window (default 30, max 180)
    """
    days = max(1, min(180, days))
    since_ts = int(time.time()) - days * 86400

    with db.get_db() as conn:
        rows    = db.get_investor_flows(conn, since_ts)
        snap_ts = db.latest_snapshot_ts(conn)

    daily = [
        {
            "date":     date.fromtimestamp(r["date_ts"]).isoformat(),
            "fipi_net": r["fipi_net_usd_mn"],
            "lipi_net": r["lipi_net_usd_mn"],
        }
        for r in rows
    ]

    summary = None
    if daily:
        fipi_total = sum(d["fipi_net"] or 0 for d in daily)
        summary = {
            "fipi_net_total": round(fipi_total, 2),
            "fipi_trend": (
                "net_buyer" if fipi_total > 5
                else "net_seller" if fipi_total < -5
                else "mixed"
            ),
        }

    no_data = not daily
    result = _stamp({
        "period_days": days,
        "unit":        "USD_mn",
        "daily":       daily,
        "summary":     summary,
        "caveats": [
            "FIPI/LIPI data is unavailable — PSX does not expose this via a public API. "
            "Data will appear here automatically if a feed is configured."
        ] if no_data else [],
    }, snap_ts)
    if no_data:
        result["is_stale"] = True
    return result


@mcp.tool()
def get_unusual_volume(threshold: float = 2.0) -> dict:
    """
    Symbols trading at or above `threshold` × their 20-day average volume today.
    Computed from existing daily_ohlcv + today's market snapshot — no new scraping.

    Args:
      threshold: minimum volume-to-20d-avg ratio (default 2.0)
    """
    threshold = max(1.1, min(10.0, threshold))

    with db.get_db() as conn:
        rows    = db.get_unusual_volume_stocks(conn, threshold)
        snap_ts = db.latest_snapshot_ts(conn)

    matches = [
        {
            "symbol":          r["symbol"],
            "volume_today":    r["volume_today"],
            "avg_20d":         round(r["avg_20d"], 0),
            "ratio":           r["ratio"],
            "price_change_pct": round(r["change_pct"] or 0, 2),
        }
        for r in rows
    ]

    return _stamp({
        "threshold": threshold,
        "count":     len(matches),
        "matches":   matches,
    }, snap_ts)


# ── Screener ──────────────────────────────────────────────────────────────────

@mcp.tool()
def run_screener(
    change_pct_min:    float | None = None,
    change_pct_max:    float | None = None,
    volume_min:        int   | None = None,
    volume_vs_avg_min: float | None = None,
    rsi_min:           float | None = None,
    rsi_max:           float | None = None,
    above_sma50:       bool  | None = None,
    sector:            str   | None = None,
) -> dict:
    """
    Screen PSX stocks using today's market data and technical indicators.

    Each result includes a reasons[] list explaining exactly which values
    caused the stock to pass — not just the ticker.

    Args:
      change_pct_min:    minimum % change today (e.g. 2.0 for stocks up >2%)
      change_pct_max:    maximum % change today (e.g. -2.0 for losers)
      volume_min:        minimum raw volume today
      volume_vs_avg_min: minimum ratio of today's volume to 20d avg (e.g. 2.0 = unusual)
      rsi_min:           minimum RSI-14 value
      rsi_max:           maximum RSI-14 value (e.g. 30 for oversold)
      above_sma50:       True = price above SMA50, False = below
      sector:            filter by sector name (case-insensitive, partial match)
    """
    with db.get_db() as conn:
        market  = db.get_latest_market(conn)
        snap_ts = db.latest_snapshot_ts(conn)

    filtered = list(market)

    # Fast price/volume filters first (no DB reads)
    if change_pct_min is not None:
        filtered = [r for r in filtered if (r.get("change_pct") or 0) >= change_pct_min]
    if change_pct_max is not None:
        filtered = [r for r in filtered if (r.get("change_pct") or 0) <= change_pct_max]
    if volume_min is not None:
        filtered = [r for r in filtered if (r.get("volume") or 0) >= volume_min]
    if sector:
        sl = sector.lower()
        filtered = [r for r in filtered if sl in (r.get("sector") or "").lower()]

    needs_history = (
        rsi_min is not None or rsi_max is not None
        or above_sma50 is not None
        or volume_vs_avg_min is not None
    )

    results = []
    for row in filtered:
        sym       = row["symbol"]
        price_val = row.get("current") or 0
        chg       = row.get("change_pct") or 0
        vol_today = row.get("volume") or 0
        reasons: list[str] = []

        # Narrate why it passed the basic filters
        if change_pct_min is not None or change_pct_max is not None:
            reasons.append(f"change {chg:+.2f}%")
        if volume_min is not None:
            reasons.append(f"volume {vol_today:,}")
        if sector:
            reasons.append(f"sector match: {row.get('sector', '?')}")

        if needs_history:
            try:
                with db.get_db() as conn:
                    hist = db.get_daily_ohlcv(conn, sym, 220)
                if len(hist) < 20:
                    continue

                closes  = pd.Series([r["close"] for r in hist], dtype=float)
                vols_h  = [r["volume"] or 0 for r in hist]
                n       = len(closes)

                # Volume vs 20d avg
                if volume_vs_avg_min is not None:
                    nonzero = [v for v in vols_h[-20:] if v]
                    if not nonzero:
                        continue
                    avg20 = float(np.mean(nonzero))
                    ratio = vol_today / avg20 if avg20 > 0 else 0
                    if ratio < volume_vs_avg_min:
                        continue
                    reasons.append(f"volume {ratio:.1f}× 20d avg")

                # RSI
                if rsi_min is not None or rsi_max is not None:
                    rsi_s   = ind.compute_rsi(closes)
                    rsi_val = float(rsi_s.iloc[-1])
                    if np.isnan(rsi_val):
                        continue
                    if rsi_min is not None and rsi_val < rsi_min:
                        continue
                    if rsi_max is not None and rsi_val > rsi_max:
                        continue
                    reasons.append(f"RSI {rsi_val:.1f} ({_rsi_state(rsi_val)})")

                # SMA50
                if above_sma50 is not None:
                    if n < 50:
                        continue
                    sma50 = float(ind.compute_sma(closes, 50).iloc[-1])
                    if np.isnan(sma50):
                        continue
                    if above_sma50 and price_val < sma50:
                        continue
                    if not above_sma50 and price_val > sma50:
                        continue
                    dist = (price_val - sma50) / sma50 * 100
                    label = "above" if above_sma50 else "below"
                    reasons.append(f"{label} SMA50 by {abs(dist):.1f}%")

            except Exception:
                continue

        results.append({
            "symbol":     sym,
            "name":       row.get("name"),
            "sector":     row.get("sector"),
            "price":      round(price_val, 2),
            "change_pct": round(chg, 2),
            "volume":     vol_today,
            "reasons":    reasons,
        })

    filters_applied = {k: v for k, v in {
        "change_pct_min":    change_pct_min,
        "change_pct_max":    change_pct_max,
        "volume_min":        volume_min,
        "volume_vs_avg_min": volume_vs_avg_min,
        "rsi_min":           rsi_min,
        "rsi_max":           rsi_max,
        "above_sma50":       above_sma50,
        "sector":            sector,
    }.items() if v is not None}

    return _stamp({
        "filters_applied": filters_applied,
        "count":           len(results),
        "results":         results,
    }, snap_ts)


# ── History with downsampling ─────────────────────────────────────────────────

@mcp.tool()
def get_history(symbol: str, period: str = "3M", full: bool = False) -> dict:
    """
    End-of-day price history for a PSX symbol.

    Downsamples to ≤ 60 points by default (weekly aggregation for periods > 1M).
    Always includes a stats summary regardless of downsampling.
    Pass full=True to get all raw daily rows with no cap.

    Args:
      symbol: PSX ticker
      period: "1M", "3M", "6M", "1Y", or "2Y" (default "3M")
      full:   return all raw daily rows without downsampling
    """
    symbol = symbol.upper().strip()
    period_map = {"1M": 22, "3M": 66, "6M": 132, "1Y": 252, "2Y": 504}
    if period not in period_map:
        return _stamp({"error": f"period must be one of {list(period_map)}"}, None)

    days = period_map[period]

    with db.get_db() as conn:
        records = db.get_daily_ohlcv(conn, symbol, days)
        snap_ts = db.latest_snapshot_ts(conn)

    if not records:
        collector.seed_daily_history(symbol)
        with db.get_db() as conn:
            records = db.get_daily_ohlcv(conn, symbol, days)

    if not records:
        return _stamp({"symbol": symbol, "error": "No history available", "data": []}, snap_ts)

    closes  = [r["close"]       for r in records]
    volumes = [r["volume"] or 0 for r in records]

    # Stats summary (always from the full raw set before downsampling)
    peak   = closes[0]
    max_dd = 0.0
    for c in closes:
        if c > peak:
            peak = c
        dd = (peak - c) / peak * 100 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    summary = {
        "period_high":       round(max(closes), 2),
        "period_low":        round(min(closes), 2),
        "pct_change":        round((closes[-1] - closes[0]) / closes[0] * 100, 2) if closes[0] else None,
        "max_drawdown_pct":  round(-max_dd, 2),
        "avg_volume":        round(sum(volumes) / len(volumes)) if volumes else None,
    }

    # Build daily rows
    raw_rows = [
        {
            "date":   date.fromtimestamp(r["date_ts"]).isoformat(),
            "open":   r["open"],
            "close":  r["close"],
            "volume": r["volume"],
        }
        for r in records
    ]

    if full or len(raw_rows) <= 60:
        data        = raw_rows
        downsampled = False
    else:
        # Weekly aggregation: group by ISO (year, week)
        def _week(row: dict):
            return date.fromisoformat(row["date"]).isocalendar()[:2]

        data = []
        for _, week_iter in groupby(raw_rows, key=_week):
            week = list(week_iter)
            data.append({
                "date":   week[-1]["date"],
                "open":   week[0]["open"],
                "close":  week[-1]["close"],
                "volume": sum(r["volume"] or 0 for r in week),
            })
        downsampled = True

    return _stamp({
        "symbol":      symbol,
        "period":      period,
        "points":      len(data),
        "downsampled": downsampled,
        "summary":     summary,
        "data":        data,
    }, snap_ts)


# ── Retrofitted existing tools ────────────────────────────────────────────────

@mcp.tool()
def get_stock_price(symbol: str) -> dict:
    """
    Get the latest stored price and stats for a PSX-listed symbol.

    Returns current price, LDCP, open/high/low, change %, volume, sector.
    Prices are in PKR. Data is delayed ~15 min during market hours.

    Args:
      symbol: PSX ticker, e.g. "HBL", "OGDC", "LUCK"
    """
    symbol = symbol.upper().strip()
    with db.get_db() as conn:
        market  = db.get_latest_market(conn)
        info    = db.get_symbol_info(conn, symbol)
        snap_ts = db.latest_snapshot_ts(conn)

    snap = next((r for r in market if r["symbol"] == symbol), None)
    if not snap and not info:
        return _stamp({"error": f"Symbol '{symbol}' not found"}, None)

    return _stamp({**(info or {}), **(snap or {}), "symbol": symbol}, snap_ts)


@mcp.tool()
def get_kse100_index() -> dict:
    """
    Get the latest KSE-100 index value, change, and change %.
    Also returns KSE-100 PR, All Share, KSE-30, and KMI-30 if available.
    """
    with db.get_db() as conn:
        indices = db.get_all_indices_latest(conn)
        snap_ts = db.latest_snapshot_ts(conn)

    by_code  = {r["code"]: r for r in indices}
    priority = ["KSE100", "KSE100PR", "ALLSHR", "KSE30", "KMI30"]

    return _stamp({
        "indices": {code: by_code[code] for code in priority if code in by_code},
        "all":     indices,
    }, snap_ts)


@mcp.tool()
def get_top_movers(mover_type: str = "gainers", n: int = 10) -> dict:
    """
    Get today's top movers from the latest market snapshot.

    Args:
      mover_type: "gainers", "losers", or "volume"
      n:          number of results (1–50, default 10)
    """
    mover_type = mover_type.lower()
    if mover_type not in ("gainers", "losers", "volume"):
        return _stamp({"error": "mover_type must be 'gainers', 'losers', or 'volume'"}, None)
    n = max(1, min(50, n))

    with db.get_db() as conn:
        market  = db.get_latest_market(conn)
        snap_ts = db.latest_snapshot_ts(conn)

    key = {
        "gainers": lambda r: -(r.get("change_pct") or 0),
        "losers":  lambda r:  (r.get("change_pct") or 0),
        "volume":  lambda r: -(r.get("volume")     or 0),
    }[mover_type]

    return _stamp({
        "type":    mover_type,
        "results": sorted(market, key=key)[:n],
    }, snap_ts)


@mcp.tool()
def get_technical_signals(symbol: str) -> dict:
    """
    Compute RSI (14), MACD (12/26/9), SMA20, SMA50, SMA200, and Bollinger Bands
    for a symbol using stored daily price history.

    Returns the latest value for each indicator plus interpretation labels.

    Args:
      symbol: PSX ticker
    """
    symbol = symbol.upper().strip()

    with db.get_db() as conn:
        hist    = db.get_daily_ohlcv(conn, symbol, 500)
        snap_ts = db.latest_snapshot_ts(conn)

    if len(hist) < 20:
        return _stamp(
            {"error": f"Insufficient history for {symbol} ({len(hist)} records)"},
            snap_ts,
        )

    closes      = pd.Series([r["close"] for r in hist], dtype=float)
    latest_price = float(closes.iloc[-1])
    n            = len(closes)

    # RSI
    rsi_s   = ind.compute_rsi(closes)
    rsi_val = float(rsi_s.iloc[-1])
    rsi_out = (
        {"value": round(rsi_val, 2), "label": _rsi_state(rsi_val)}
        if not np.isnan(rsi_val) else None
    )

    # MACD
    macd_s, sig_s, hist_s = ind.compute_macd(closes)
    mv, sv = float(macd_s.iloc[-1]), float(sig_s.iloc[-1])
    macd_out = (
        {"macd": round(mv, 4), "signal": round(sv, 4), "label": _macd_state(hist_s)}
        if not (np.isnan(mv) or np.isnan(sv)) else None
    )

    # MAs
    sma50_val  = float(ind.compute_sma(closes, 50).iloc[-1])  if n >= 50  else None
    sma200_val = float(ind.compute_sma(closes, 200).iloc[-1]) if n >= 200 else None
    ma_cross   = None
    if sma50_val and sma200_val:
        ma_cross = "golden_cross" if sma50_val > sma200_val else "death_cross"

    # Bollinger
    bu, bm, bl = ind.compute_bb(closes)
    u, m, l    = float(bu.iloc[-1]), float(bm.iloc[-1]), float(bl.iloc[-1])
    bb_out     = (
        {"upper": round(u, 2), "mid": round(m, 2), "lower": round(l, 2),
         "position": _bb_pos(latest_price, u, m, l)}
        if not any(np.isnan(x) for x in (u, m, l)) else None
    )

    return _stamp({
        "symbol":    symbol,
        "price":     round(latest_price, 2),
        "rsi":       rsi_out,
        "macd":      macd_out,
        "sma20":     round(float(ind.compute_sma(closes, 20).iloc[-1]), 2) if n >= 20 else None,
        "sma50":     round(sma50_val, 2)  if sma50_val  else None,
        "sma200":    round(sma200_val, 2) if sma200_val else None,
        "ma_cross":  ma_cross,
        "bollinger": bb_out,
    }, snap_ts)


@mcp.tool()
def data_quality_check(quick: bool = False) -> dict:
    """
    Run a full data quality check against the local PSX database.

    Returns:
      overall: green | yellow | red
      price_freshness: compares 10 random stored prices against live PSX data
      history: checks daily_ohlcv completeness and gaps for watchlist symbols
      stale: flags if no new snapshot arrived in the last 5 min during market hours

    Args:
      quick: if True, skip the live re-fetch (faster, no network call)
    """
    result = verify.run_all(quick=quick)
    return _stamp(result, None)


@mcp.tool()
def get_data_coverage() -> dict:
    """
    Report historical OHLCV data coverage across all PSX symbols.

    Returns counts by category (full/partial/thin/no data) and per-symbol
    detail for key stocks.
    """
    with db.get_db() as conn:
        result  = db.get_coverage_report(conn)
        snap_ts = db.latest_snapshot_ts(conn)
    return _stamp(result, snap_ts)


# ── Phase 3: system health ────────────────────────────────────────────────────

# Intraday sources are only considered stale when the market is open.
_INTRADAY_SOURCES = {"market_watch", "indices"}
# Staleness thresholds in seconds per source
_STALE_THRESHOLDS = {
    "market_watch":  300,    # 5 min during market hours
    "indices":       300,
    "screener":      90_000, # 25 h (refreshed daily)
    "announcements": 90_000,
    "payouts":       90_000,
}


def _source_is_stale(source: str, last_success_ts: int | None, now_ts: int, status: str) -> bool:
    if last_success_ts is None:
        return True
    threshold = _STALE_THRESHOLDS.get(source, 300)
    if source in _INTRADAY_SOURCES:
        return status == "open" and (now_ts - last_success_ts) > threshold
    return (now_ts - last_success_ts) > threshold


@mcp.tool()
def get_system_health() -> dict:
    """
    Per-source scrape health and overall system status.

    overall:
      'healthy'  — all sources fresh, zero consecutive failures
      'degraded' — ≥1 source stale/failing, but market_watch is still working
      'down'     — market_watch (core price feed) is stale or has any failures

    Use this before making time-sensitive investment decisions to confirm the
    data pipeline is running normally.
    """
    now      = datetime.now(PKT)
    now_ts   = int(now.timestamp())
    raw_stat = collector.market_status()
    mkt_str  = "pre_open" if raw_stat == "pre" else raw_stat

    with db.get_db() as conn:
        health_rows = db.get_all_source_health(conn)

    sources = []
    for row in health_rows:
        src         = row["source"]
        last_ok_ts  = row.get("last_success_ts")
        last_att_ts = row.get("last_attempt_ts")
        consec      = row.get("consecutive_failures", 0)
        is_stale    = _source_is_stale(src, last_ok_ts, now_ts, raw_stat)

        sources.append({
            "name":                src,
            "last_success":        datetime.fromtimestamp(last_ok_ts,  PKT).isoformat() if last_ok_ts  else None,
            "last_attempt":        datetime.fromtimestamp(last_att_ts, PKT).isoformat() if last_att_ts else None,
            "consecutive_failures": consec,
            "failures_24h":        row.get("failures_24h", 0),
            "rows_last_scrape":    row.get("rows_last_scrape"),
            "is_stale":            is_stale,
            "note":                row.get("last_failure_reason") if consec > 0 else None,
        })

    mw = next((s for s in sources if s["name"] == "market_watch"), None)
    if mw is None:
        overall = "down"   # market_watch has never run successfully
    elif mw["is_stale"] or mw["consecutive_failures"] > 0:
        overall = "down"
    elif any(s["is_stale"] or s["consecutive_failures"] > 0 for s in sources):
        overall = "degraded"
    else:
        overall = "healthy"

    return {
        "overall":       overall,
        "market_status": mkt_str,
        "sources":       sources,
        "as_of":         now.isoformat(),
    }


# ── Phase 5: Research & Analytics tools ──────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 1 — Relative Strength Ranking
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_relative_strength_ranking(min_volume: int = 50000) -> dict:
    """
    Rank all liquid PSX equity stocks by relative strength across four timeframes.

    Returns a composite RS score (weighted multi-period return) and percentile
    rank for each stock.  Top 50 and bottom 50 are returned.

    Methodology:
      RS score = 12M×40% + 6M×30% + 3M×20% + 1M×10%
      (weights drop to whichever periods are available)

    Filters applied:
      - Excludes ETFs, debt instruments
      - Requires ≥ 20 days of history
      - Requires average 20-day volume ≥ min_volume

    Args:
      min_volume: minimum 20-day avg volume (default 50,000)
    """
    with db.get_db() as conn:
        rows    = db.get_rs_bulk_data(conn, min_avg_vol=min_volume)
        snap_ts = db.latest_snapshot_ts(conn)

    ranked: list[dict] = []
    for r in rows:
        p = r["price_now"]
        if not p:
            continue

        ret_1m  = (p / r["price_1m"]  - 1) * 100 if r["price_1m"]  else None
        ret_3m  = (p / r["price_3m"]  - 1) * 100 if r["price_3m"]  else None
        ret_6m  = (p / r["price_6m"]  - 1) * 100 if r["price_6m"]  else None
        ret_12m = (p / r["price_12m"] - 1) * 100 if r["price_12m"] else None

        if ret_1m is None or ret_3m is None:
            continue  # need at least 1M + 3M

        w_sum, w_total = 0.0, 0.0
        if ret_12m is not None:
            w_sum += ret_12m * 0.40; w_total += 0.40
        if ret_6m is not None:
            w_sum += ret_6m  * 0.30; w_total += 0.30
        w_sum += ret_3m * 0.20; w_total += 0.20
        w_sum += ret_1m * 0.10; w_total += 0.10

        rs_score = w_sum / w_total if w_total else 0.0

        ranked.append({
            "symbol":      r["symbol"],
            "name":        r["name"],
            "sector":      r["sector"],
            "price":       round(p, 2),
            "ret_1m":      round(ret_1m,  2),
            "ret_3m":      round(ret_3m,  2),
            "ret_6m":      round(ret_6m,  2) if ret_6m  is not None else None,
            "ret_12m":     round(ret_12m, 2) if ret_12m is not None else None,
            "rs_score":    round(rs_score, 2),
            "avg_vol_20d": round(r["avg_vol_20d"]) if r["avg_vol_20d"] else None,
        })

    n = len(ranked)
    if n == 0:
        return _stamp({"error": "No stocks with sufficient data", "top_50": [], "bottom_50": []}, snap_ts)

    # Assign percentile ranks (ascending RS → percentile 0..100)
    ranked.sort(key=lambda x: x["rs_score"])
    for i, stock in enumerate(ranked):
        stock["percentile"] = round(i / max(n - 1, 1) * 100, 1)

    ranked.sort(key=lambda x: x["rs_score"], reverse=True)
    bottom_50 = list(reversed(ranked[max(0, n - 50):]))

    return _stamp({
        "universe_size": n,
        "min_volume":    min_volume,
        "methodology":   "RS score = 12M×40% + 6M×30% + 3M×20% + 1M×10%",
        "top_50":        ranked[:50],
        "bottom_50":     bottom_50,
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 2 — Sector Strength Engine
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_sector_strength(min_volume: int = 50000, min_stocks: int = 3) -> dict:
    """
    Aggregate sector-level momentum and breadth — identifies where money is flowing.

    For each sector returns average multi-period returns, the percentage of
    stocks trading above their SMA50 and SMA200, and a composite strength score.

    Strength score = avg_6M×0.5 + avg_3M×0.3 + avg_1M×0.2
                     + (pct_above_SMA50 − 50)×0.3
                     + (pct_above_SMA200 − 50)×0.3

    Args:
      min_volume: minimum 20-day avg volume per stock (default 50,000)
      min_stocks: minimum number of stocks a sector needs to be included (default 3)
    """
    from collections import defaultdict

    with db.get_db() as conn:
        rows    = db.get_rs_bulk_data(conn, min_avg_vol=min_volume)
        snap_ts = db.latest_snapshot_ts(conn)

    buckets: dict[str, list[dict]] = defaultdict(list)

    for r in rows:
        p = r["price_now"]
        if not p:
            continue
        sector = r["sector"] or "Unknown"

        buckets[sector].append({
            "ret_1m": (p / r["price_1m"]  - 1) * 100 if r["price_1m"]  else None,
            "ret_3m": (p / r["price_3m"]  - 1) * 100 if r["price_3m"]  else None,
            "ret_6m": (p / r["price_6m"]  - 1) * 100 if r["price_6m"]  else None,
            "above_sma50":  (p > r["sma50"])  if r["sma50"]  else None,
            "above_sma200": (p > r["sma200"]) if r["sma200"] else None,
        })

    def _avg(vals: list):
        valid = [v for v in vals if v is not None]
        return round(sum(valid) / len(valid), 2) if valid else None

    def _pct_true(flags: list):
        valid = [v for v in flags if v is not None]
        return round(sum(1 for v in valid if v) / len(valid) * 100, 1) if valid else None

    sectors_out: list[dict] = []
    for sector, stocks in buckets.items():
        if len(stocks) < min_stocks:
            continue

        avg_1m  = _avg([s["ret_1m"] for s in stocks])
        avg_3m  = _avg([s["ret_3m"] for s in stocks])
        avg_6m  = _avg([s["ret_6m"] for s in stocks])
        pct_50  = _pct_true([s["above_sma50"]  for s in stocks])
        pct_200 = _pct_true([s["above_sma200"] for s in stocks])

        components: list[float] = []
        if avg_6m  is not None: components.append(avg_6m  * 0.50)
        if avg_3m  is not None: components.append(avg_3m  * 0.30)
        if avg_1m  is not None: components.append(avg_1m  * 0.20)
        if pct_50  is not None: components.append((pct_50  - 50) * 0.30)
        if pct_200 is not None: components.append((pct_200 - 50) * 0.30)
        score = round(sum(components), 2) if components else 0.0

        sectors_out.append({
            "sector":           sector,
            "n_stocks":         len(stocks),
            "avg_1m_return":    avg_1m,
            "avg_3m_return":    avg_3m,
            "avg_6m_return":    avg_6m,
            "pct_above_sma50":  pct_50,
            "pct_above_sma200": pct_200,
            "strength_score":   score,
        })

    sectors_out.sort(key=lambda x: x["strength_score"], reverse=True)
    for i, s in enumerate(sectors_out):
        s["rank"] = i + 1

    return _stamp({
        "sector_count":          len(sectors_out),
        "min_stocks_per_sector": min_stocks,
        "min_volume_per_stock":  min_volume,
        "methodology": (
            "score = 6M×0.5 + 3M×0.3 + 1M×0.2 "
            "+ (pct_above_SMA50−50)×0.3 + (pct_above_SMA200−50)×0.3"
        ),
        "sectors": sectors_out,
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 3 — Breakout Scanner
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def scan_breakouts(min_volume: int = 50000, min_confidence: float = 30.0) -> dict:
    """
    Scan for stocks showing technical breakout signals.

    Detects (each with its own confidence contribution):
      - New 52-week / 6-month / 3-month closing high     (+30 / +20 / +10)
      - Price crossing above SMA50 (fresh crossover)     (+25)
      - Price crossing above SMA200 (fresh crossover)    (+35)
      - Price already above SMA50 / SMA200               (+10 / +15)
      - Volume ≥ 2× 20-day average                       (+up to 25)
      - RSI > 60 (bullish momentum)                      (+15)
      - RSI > 50 (positive momentum)                     (+8)
      - MACD histogram positive (bullish)                (+15)

    RSI and MACD are only computed for candidates that already have a
    preliminary score ≥ min_confidence/2, keeping runtime fast.

    Args:
      min_volume:     minimum 20-day avg volume (default 50,000)
      min_confidence: minimum confidence score 0–100 to include (default 30)
    """
    with db.get_db() as conn:
        candidates = db.get_breakout_candidates_bulk(conn, min_avg_vol=min_volume)
        snap_ts    = db.latest_snapshot_ts(conn)

    breakouts: list[dict] = []
    prelim_threshold = min_confidence * 0.5

    for r in candidates:
        p_now  = r.get("price_now")
        p_prev = r.get("price_prev")
        if not p_now or not p_prev:
            continue

        signals: list[str] = []
        score = 0.0

        # ── High breakouts ─────────────────────────────────────────────
        h52w = r.get("high_52w")
        h6m  = r.get("high_6m")
        h3m  = r.get("high_3m")

        if h52w and p_now >= h52w * 0.995:
            signals.append("new_52w_high")
            score += 30
        elif h6m and p_now >= h6m * 0.995:
            signals.append("new_6m_high")
            score += 20
        elif h3m and p_now >= h3m * 0.995:
            signals.append("new_3m_high")
            score += 10

        # ── SMA crossovers ─────────────────────────────────────────────
        sma50      = r.get("sma50")
        sma50_prev = r.get("sma50_prev")   # yesterday's SMA50 approximation
        sma200     = r.get("sma200")

        if sma50 and r["data_days"] >= 50:
            if sma50_prev and p_now > sma50 and p_prev <= sma50_prev:
                signals.append("crossed_sma50_up")
                score += 25
            elif p_now > sma50:
                signals.append("above_sma50")
                score += 10

        if sma200 and r["data_days"] >= 200:
            if p_now > sma200 and p_prev <= sma200:
                signals.append("crossed_sma200_up")
                score += 35
            elif p_now > sma200:
                signals.append("above_sma200")
                score += 15

        # ── Volume spike ───────────────────────────────────────────────
        avg_vol   = r.get("avg_vol_20d") or 0
        vol_today = r.get("vol_latest")  or 0
        vol_ratio = vol_today / avg_vol if avg_vol > 0 else 0
        if vol_ratio >= 2.0:
            signals.append(f"volume_{vol_ratio:.1f}x_avg")
            score += min(25.0, vol_ratio * 6)

        # Skip RSI/MACD computation for weak candidates
        if score < prelim_threshold:
            continue

        # ── RSI + MACD (only for real candidates) ─────────────────────
        rsi_val_out = None
        try:
            with db.get_db() as conn:
                hist = db.get_daily_ohlcv(conn, r["symbol"], 300)
            if len(hist) >= 26:
                closes = pd.Series([row["close"] for row in hist], dtype=float)

                rsi_s   = ind.compute_rsi(closes)
                rsi_val = float(rsi_s.iloc[-1])
                if not np.isnan(rsi_val):
                    rsi_val_out = round(rsi_val, 1)
                    if rsi_val > 60:
                        signals.append(f"rsi_{rsi_val:.0f}_bullish")
                        score += 15
                    elif rsi_val > 50:
                        signals.append(f"rsi_{rsi_val:.0f}_positive")
                        score += 8

                _, _, macd_hist_s = ind.compute_macd(closes)
                if _macd_state(macd_hist_s) == "bullish":
                    signals.append("macd_bullish")
                    score += 15
        except Exception:
            pass

        score = min(100.0, score)
        if score < min_confidence:
            continue

        breakouts.append({
            "symbol":         r["symbol"],
            "name":           r["name"],
            "sector":         r["sector"],
            "price":          round(p_now, 2),
            "breakout_types": signals,
            "confidence":     round(score, 1),
            "rsi":            rsi_val_out,
            "high_52w":       round(h52w,   2) if h52w   else None,
            "sma50":          round(sma50,  2) if sma50  else None,
            "sma200":         round(sma200, 2) if sma200 else None,
            "vol_ratio":      round(vol_ratio, 2) if avg_vol > 0 else None,
        })

    breakouts.sort(key=lambda x: x["confidence"], reverse=True)

    return _stamp({
        "count":          len(breakouts),
        "min_volume":     min_volume,
        "min_confidence": min_confidence,
        "breakouts":      breakouts[:100],
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 4 — Accumulation Detector
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def scan_accumulation(min_volume: int = 50000, min_score: float = 40.0) -> dict:
    """
    Detect stocks showing quiet accumulation — rising volume with range-bound
    price, the classic signature of institutional buying before a breakout.

    Score components (max 100):
      - Volume rising:  5d avg ≥ 1.5× 20d avg → +25; ≥ 1.2× → +15
      - Tight range:    5d close range < 2% → +25;  < 3.5% → +15
      - Accumulation days (vol > avg AND price move < 1.5%): 3+ → +25; 2 → +15
      - Price above SMA20                                   → +15
      - Base building (recent lows not below 20d lows)      → +10

    Args:
      min_volume: minimum 20-day avg volume (default 50,000)
      min_score:  minimum accumulation score 0–100 (default 40)
    """
    from collections import defaultdict

    with db.get_db() as conn:
        snap_ts = db.latest_snapshot_ts(conn)
        raw = conn.execute("""
            WITH ranked AS (
                SELECT symbol, close, volume, date_ts,
                       ROW_NUMBER() OVER (
                           PARTITION BY symbol ORDER BY date_ts DESC
                       ) AS rn
                FROM daily_ohlcv
                WHERE close IS NOT NULL AND close > 0 AND volume > 0
            ),
            avgs AS (
                SELECT symbol,
                       AVG(CAST(volume AS REAL))  AS avg_vol_20d,
                       AVG(close)                 AS sma20
                FROM ranked
                WHERE rn <= 20
                GROUP BY symbol
                HAVING COUNT(*) >= 15
                   AND AVG(CAST(volume AS REAL)) >= ?
            )
            SELECT r.symbol, r.close, r.volume, r.date_ts, r.rn,
                   a.avg_vol_20d, a.sma20,
                   sym.sector
            FROM ranked r
            JOIN avgs   a   ON r.symbol = a.symbol
            JOIN symbols sym ON r.symbol = sym.symbol
            WHERE sym.is_debt = 0 AND sym.is_etf = 0
              AND r.rn <= 30
            ORDER BY r.symbol, r.date_ts ASC
        """, (min_volume,)).fetchall()

    # Group by symbol
    sym_data: dict[str, dict] = defaultdict(
        lambda: {"rows": [], "avg_vol_20d": 0.0, "sma20": 0.0, "sector": ""}
    )
    for r in raw:
        sym = r["symbol"]
        sym_data[sym]["rows"].append({
            "close": r["close"], "volume": r["volume"], "date_ts": r["date_ts"]
        })
        sym_data[sym]["avg_vol_20d"] = r["avg_vol_20d"]
        sym_data[sym]["sma20"]       = r["sma20"]
        sym_data[sym]["sector"]      = r["sector"]

    results: list[dict] = []

    for symbol, data in sym_data.items():
        rows_all = data["rows"]
        if len(rows_all) < 15:
            continue

        closes = [r["close"]  for r in rows_all]
        vols   = [r["volume"] for r in rows_all]
        avg_v  = data["avg_vol_20d"]
        sma20  = data["sma20"]

        last5_closes = closes[-5:]
        last5_vols   = vols[-5:]
        cur_price    = closes[-1]

        score:   float      = 0.0
        signals: list[str]  = []

        # Signal 1 — Volume trend
        avg_vol_5 = sum(last5_vols) / len(last5_vols) if last5_vols else 0.0
        vol_ratio = avg_vol_5 / avg_v if avg_v > 0 else 0.0
        if vol_ratio >= 1.5:
            score += 25; signals.append(f"volume_rising_{vol_ratio:.1f}x_avg")
        elif vol_ratio >= 1.2:
            score += 15; signals.append(f"volume_elevated_{vol_ratio:.1f}x_avg")

        # Signal 2 — Tight price range (last 5 days)
        if last5_closes and cur_price > 0:
            rng_pct = (max(last5_closes) - min(last5_closes)) / cur_price * 100
            if rng_pct < 2.0:
                score += 25; signals.append(f"tight_range_{rng_pct:.1f}%")
            elif rng_pct < 3.5:
                score += 15; signals.append(f"moderate_range_{rng_pct:.1f}%")
        else:
            rng_pct = None

        # Signal 3 — Accumulation days (vol > avg, price barely moved)
        acc_days = 0
        for i in range(1, min(10, len(closes))):
            c_cur  = closes[-i]
            c_prev = closes[-(i + 1)]
            v_cur  = vols[-i]
            if c_prev > 0:
                pct_chg = abs(c_cur - c_prev) / c_prev * 100
                if v_cur > avg_v and pct_chg < 1.5:
                    acc_days += 1
        if acc_days >= 3:
            score += 25; signals.append(f"{acc_days}_accumulation_days")
        elif acc_days >= 2:
            score += 15; signals.append(f"{acc_days}_accumulation_days")

        # Signal 4 — Price above SMA20
        if sma20 and cur_price > sma20:
            score += 15; signals.append("above_sma20")

        # Signal 5 — Base building (recent 10d lows not below 20d lows)
        if len(closes) >= 20:
            low_10d = min(closes[-10:])
            low_20d = min(closes[-20:])
            if low_10d >= low_20d * 0.99:
                score += 10; signals.append("base_building")

        score = min(100.0, score)
        if score < min_score:
            continue

        results.append({
            "symbol":             symbol,
            "sector":             data["sector"],
            "price":              round(cur_price, 2),
            "accumulation_score": round(score, 1),
            "signals":            signals,
            "metrics": {
                "avg_vol_20d":       round(avg_v),
                "avg_vol_5d":        round(avg_vol_5),
                "vol_ratio_5d_vs_20d": round(vol_ratio, 2),
                "price_range_5d_pct": round(rng_pct, 2) if rng_pct is not None else None,
                "accumulation_days": acc_days,
                "above_sma20":       cur_price > sma20 if sma20 else None,
            },
        })

    results.sort(key=lambda x: x["accumulation_score"], reverse=True)

    return _stamp({
        "count":       len(results),
        "min_volume":  min_volume,
        "min_score":   min_score,
        "methodology": (
            "volume_rise(25) + tight_range(25) + accum_days(25) "
            "+ above_sma20(15) + base_building(10)"
        ),
        "results": results[:50],
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 5 — Dividend Quality Analysis
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_dividend_profile(symbol: str) -> dict:
    """
    In-depth dividend quality analysis for a single PSX stock.

    Fetches fresh payout history on demand and evaluates:
      - Current yield (from screener)
      - Payout history by fiscal year (cash + bonus, % of face value)
      - Consecutive years with cash dividends
      - Dividend CAGR over available history
      - Consistency score (0–100)
      - Sustainability score (0–100, penalises unsustainably high yields)
      - Classification: reliable_dividend | irregular_dividend |
                         dividend_trap | no_dividend

    Note: payout amounts are % of face value (typically PKR 10 per share).
    Actual PKR per share = amount_pct × 0.10

    Args:
      symbol: PSX ticker, e.g. "FFC", "MCB", "ENGRO"
    """
    symbol  = symbol.upper().strip()
    caveats: list[str] = []

    with db.get_db() as conn:
        fund    = db.get_fundamentals(conn, symbol)
        info    = db.get_symbol_info(conn, symbol)
        snap_ts = db.latest_snapshot_ts(conn)

    # Fetch fresh payout data on demand
    collector.refresh_payouts(symbol)

    with db.get_db() as conn:
        payouts = db.get_payouts(conn, symbol, limit=60)

    # Aggregate by fiscal year
    from collections import defaultdict
    year_cash:  dict[int, float] = defaultdict(float)
    year_bonus: dict[int, float] = defaultdict(float)
    year_count: dict[int, int]   = defaultdict(int)

    for p in payouts:
        pe = p.get("period_end") or ""
        yr = int(pe[:4]) if len(pe) >= 4 else None
        if yr is None:
            continue
        amt = p.get("amount_pct") or 0.0
        if p.get("payout_type") == "cash":
            year_cash[yr]  += amt
            year_count[yr] += 1
        elif p.get("payout_type") == "bonus":
            year_bonus[yr] += amt

    years_with_cash = sorted(year_cash.keys())

    # Dividend CAGR
    div_cagr = None
    if len(years_with_cash) >= 2:
        oldest_yr  = years_with_cash[0]
        newest_yr  = years_with_cash[-1]
        oldest_div = year_cash[oldest_yr]
        newest_div = year_cash[newest_yr]
        n_yrs      = newest_yr - oldest_yr
        if n_yrs > 0 and oldest_div > 0 and newest_div > 0:
            div_cagr = round(((newest_div / oldest_div) ** (1 / n_yrs) - 1) * 100, 2)

    # Consecutive years counting backward from most recent
    consecutive = 0
    if years_with_cash:
        for yr in range(max(years_with_cash), max(years_with_cash) - 15, -1):
            if yr in year_cash and year_cash[yr] > 0:
                consecutive += 1
            else:
                break

    current_yield = fund.get("dividend_yield_pct") if fund else None
    pe_ratio      = fund.get("pe")                 if fund else None

    # Sustainability score
    sustainability = 50
    sus_flags: list[str] = []

    if current_yield:
        if current_yield > 15:
            sustainability -= 20
            sus_flags.append(f"Very high yield {current_yield:.1f}% — possible price distress or special dividend")
        elif current_yield > 10:
            sustainability -= 8
            sus_flags.append(f"High yield {current_yield:.1f}% — verify payout consistency")
        elif current_yield >= 5:
            sustainability += 12
            sus_flags.append(f"Healthy yield {current_yield:.1f}%")
        elif current_yield >= 3:
            sustainability += 5

    if consecutive >= 7:
        sustainability += 30
    elif consecutive >= 5:
        sustainability += 22
    elif consecutive >= 3:
        sustainability += 14
    elif consecutive >= 1:
        sustainability += 5

    if div_cagr is not None:
        if div_cagr > 10:
            sustainability += 15; sus_flags.append(f"Dividend CAGR {div_cagr:.1f}% — growing payouts")
        elif div_cagr > 0:
            sustainability += 8;  sus_flags.append(f"Dividend CAGR {div_cagr:.1f}%")
        else:
            sustainability -= 12; sus_flags.append(f"Dividend CAGR {div_cagr:.1f}% — payouts shrinking")

    if pe_ratio and 0 < pe_ratio < 15:
        sustainability += 8;  sus_flags.append(f"Low PE {pe_ratio:.1f}x supports dividend capacity")
    elif pe_ratio and pe_ratio > 30:
        sustainability -= 8;  sus_flags.append(f"High PE {pe_ratio:.1f}x may squeeze future dividends")

    sustainability = max(0, min(100, sustainability))
    consistency    = min(100, consecutive * 15)

    # Classification
    if consecutive >= 5 and sustainability >= 65:
        classification        = "reliable_dividend"
        classification_reason = (
            f"{consecutive} consecutive years of cash dividends with "
            f"sustainability score {sustainability}/100"
        )
    elif current_yield and current_yield > 12 and consecutive < 3:
        classification        = "dividend_trap"
        classification_reason = (
            f"Very high yield {current_yield:.1f}% combined with "
            f"only {consecutive} year(s) of consistent history — investigate price decline"
        )
    elif consecutive >= 1 or payouts:
        classification        = "irregular_dividend"
        classification_reason = (
            f"Has paid cash dividends but history is short ({consecutive} yr) "
            "or inconsistent — insufficient data for reliable classification"
        )
    else:
        classification        = "no_dividend"
        classification_reason = "No cash dividend history found in database"

    if len(years_with_cash) < 3:
        caveats.append(
            f"Only {len(years_with_cash)} year(s) of payout data available — "
            "classification accuracy improves with more history"
        )
    caveats.append("Amounts are % of face value (PKR 10). Actual per-share = amount × 0.10")

    payout_history = [
        {
            "year":           yr,
            "cash_total_pct": round(year_cash[yr],  2) if yr in year_cash  else None,
            "bonus_pct":      round(year_bonus[yr], 2) if yr in year_bonus else None,
            "payment_count":  year_count.get(yr, 0),
        }
        for yr in sorted(set(list(year_cash.keys()) + list(year_bonus.keys())), reverse=True)
    ]

    return _stamp({
        "symbol":               symbol,
        "name":                 info["name"]   if info else None,
        "sector":               info["sector"] if info else None,
        "current_yield_pct":    current_yield,
        "pe_ratio":             pe_ratio,
        "consecutive_years":    consecutive,
        "dividend_cagr_pct":    div_cagr,
        "consistency_score":    consistency,
        "sustainability_score": sustainability,
        "sustainability_flags": sus_flags,
        "classification":       classification,
        "classification_reason": classification_reason,
        "payout_history":       payout_history,
        "caveats":              caveats,
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 6 — Fundamental Growth Analysis
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_growth_profile(symbol: str) -> dict:
    """
    Fundamental growth analysis for a PSX stock using all available data.

    Computes price-based growth as a business performance proxy, evaluates
    current valuation metrics, and produces a growth score with explanations.

    Data available on PSX public feeds:
      ✓ EPS (current, from screener)
      ✓ PE ratio
      ✓ Market cap
      ✓ Dividend yield
      ✓ Full OHLCV history (price-based growth proxy)

    Not available without financial statement scraping:
      ✗ Revenue / profit time series
      ✗ Historical EPS series
      ✗ Balance sheet (book value, debt)
      ✗ ROE / ROA

    Args:
      symbol: PSX ticker
    """
    symbol  = symbol.upper().strip()
    caveats: list[str] = []

    with db.get_db() as conn:
        fund    = db.get_fundamentals(conn, symbol)
        info    = db.get_symbol_info(conn, symbol)
        hist    = db.get_daily_ohlcv(conn, symbol, 510)
        snap_ts = db.latest_snapshot_ts(conn)

    if not fund and not hist:
        return _stamp({"symbol": symbol, "error": "No data available"}, snap_ts)

    # Price-based growth (proxy for business performance)
    price_growth: dict[str, float | None] = {}
    if hist and len(hist) >= 22:
        closes = [r["close"] for r in hist]
        cur    = closes[-1]
        for label, n in [("1m", 22), ("3m", 66), ("6m", 132), ("1y", 252), ("2y", 504)]:
            if len(closes) > n:
                base = closes[-(n + 1)]
                if base > 0:
                    price_growth[f"price_{label}_pct"] = round((cur / base - 1) * 100, 2)
    else:
        caveats.append("Less than 1 month of history — price growth unavailable")

    pe         = fund.get("pe")                 if fund else None
    eps        = fund.get("eps")                if fund else None
    mcap       = fund.get("market_cap_pkr_mn")  if fund else None
    yield_pct  = fund.get("dividend_yield_pct") if fund else None
    shares_out = fund.get("shares_outstanding") if fund else None

    eps_yield = round(1 / pe * 100, 2) if pe and pe > 0 else None

    # Growth score
    growth_score = 50
    growth_flags: list[str] = []

    y1 = price_growth.get("price_1y_pct")
    y3m = price_growth.get("price_3m_pct")

    if y1 is not None:
        if y1 > 80:
            growth_score += 25; growth_flags.append(f"Exceptional 1Y price growth +{y1:.1f}%")
        elif y1 > 40:
            growth_score += 18; growth_flags.append(f"Strong 1Y growth +{y1:.1f}%")
        elif y1 > 15:
            growth_score += 10; growth_flags.append(f"Positive 1Y growth +{y1:.1f}%")
        elif y1 < -30:
            growth_score -= 25; growth_flags.append(f"Heavy 1Y decline {y1:.1f}%")
        elif y1 < -10:
            growth_score -= 12; growth_flags.append(f"Negative 1Y performance {y1:.1f}%")

    if y3m is not None:
        if y3m > 20:
            growth_score += 10; growth_flags.append(f"Accelerating 3M trend +{y3m:.1f}%")
        elif y3m < -10:
            growth_score -= 8;  growth_flags.append(f"Weak 3M momentum {y3m:.1f}%")

    if pe is not None and pe > 0:
        if pe < 5:
            growth_score += 18; growth_flags.append(f"Very low PE {pe:.1f}x — deep value territory")
        elif pe < 10:
            growth_score += 12; growth_flags.append(f"Low PE {pe:.1f}x — potentially undervalued")
        elif pe > 40:
            growth_score -= 10; growth_flags.append(f"High PE {pe:.1f}x — growth premium priced in")
        elif pe > 25:
            growth_score -= 4;  growth_flags.append(f"Moderate PE {pe:.1f}x")

    if eps is not None:
        if eps > 0:
            growth_score += 10; growth_flags.append(f"Profitable: EPS PKR {eps:.2f}")
        elif eps <= 0:
            growth_score -= 20; growth_flags.append(f"Loss-making: EPS PKR {eps:.2f}")

    if yield_pct and yield_pct >= 5:
        growth_score += 8; growth_flags.append(f"High dividend yield {yield_pct:.1f}%")

    growth_score = max(0, min(100, growth_score))

    if pe and pe > 0:
        if growth_score >= 70:   valuation_view = "attractive"
        elif growth_score >= 50: valuation_view = "fairly_valued"
        else:                    valuation_view = "stretched_or_declining"
    else:
        valuation_view = "insufficient_data"

    return _stamp({
        "symbol":  symbol,
        "name":    info["name"]   if info else None,
        "sector":  info["sector"] if info else None,
        "valuation": {
            "pe":                pe,
            "eps_pkr":           eps,
            "eps_yield_pct":     eps_yield,
            "market_cap_pkr_mn": mcap,
            "dividend_yield_pct": yield_pct,
            "shares_outstanding": shares_out,
        },
        "price_growth":   price_growth,
        "growth_score":   growth_score,
        "valuation_view": valuation_view,
        "growth_flags":   growth_flags,
        "data_limitations": [
            "Revenue/profit series: not available (requires financial statement scraping)",
            "Historical EPS series: not available (screener gives current EPS only)",
            "ROE / ROA: not available (book value not on PSX public feeds)",
            "Debt / leverage metrics: not available",
        ],
        "caveats": caveats,
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 7 — Quality Score System
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_quality_rankings(min_volume: int = 50000, top_n: int = 50) -> dict:
    """
    Composite 0–100 quality score for all liquid PSX stocks.

    Score components:
      Technical  (35 pts): RS percentile (20) + above SMA50 (8) + above SMA200 (7)
      Valuation  (25 pts): PE attractiveness vs universe (lower PE → higher score)
      Dividend   (20 pts): yield attractiveness (capped at 10) + payout coverage (10)
      Liquidity  (20 pts): average volume percentile vs universe

    Categories:
      Elite   80–100  |  Strong  60–79
      Average 40–59   |  Weak    0–39

    Args:
      min_volume: minimum 20-day avg volume (default 50,000)
      top_n:      stocks returned in each of top / bottom lists (default 50)
    """
    with db.get_db() as conn:
        rs_data  = db.get_rs_bulk_data(conn, min_avg_vol=min_volume)
        fund_all = db.get_all_fundamentals_bulk(conn)
        snap_ts  = db.latest_snapshot_ts(conn)

    fund_map = {f["symbol"]: f for f in fund_all}

    # ── Pre-compute RS scores ──────────────────────────────────────────────
    def _rs(r: dict) -> float | None:
        p = r["price_now"]
        if not p: return None
        w, wt = 0.0, 0.0
        for price_key, weight in [
            ("price_12m", 0.40), ("price_6m", 0.30),
            ("price_3m",  0.20), ("price_1m", 0.10),
        ]:
            if r[price_key]:
                w  += (p / r[price_key] - 1) * weight
                wt += weight
        return w / wt if wt else None

    rs_pairs  = [(r["symbol"], _rs(r)) for r in rs_data]
    valid_rs  = sorted([(s, v) for s, v in rs_pairs if v is not None], key=lambda x: x[1])
    rs_pct    = {s: i / max(len(valid_rs) - 1, 1) for i, (s, _) in enumerate(valid_rs)}

    # ── PE percentile (higher rank = lower PE = better value) ─────────────
    pe_pairs   = [(f["symbol"], f["pe"]) for f in fund_all
                  if f.get("pe") and 0 < f["pe"] < 200]
    pe_sorted  = sorted(pe_pairs, key=lambda x: x[1], reverse=True)
    pe_pct     = {s: i / max(len(pe_sorted) - 1, 1) for i, (s, _) in enumerate(pe_sorted)}

    # ── Volume percentile ─────────────────────────────────────────────────
    vol_pairs  = sorted(
        [(r["symbol"], r["avg_vol_20d"]) for r in rs_data if r["avg_vol_20d"]],
        key=lambda x: x[1],
    )
    vol_pct    = {s: i / max(len(vol_pairs) - 1, 1) for i, (s, _) in enumerate(vol_pairs)}

    # ── Payout coverage: symbols with at least one payout record ──────────
    with db.get_db() as conn:
        payout_syms = {
            r["symbol"] for r in
            conn.execute("SELECT DISTINCT symbol FROM payouts WHERE payout_type='cash'").fetchall()
        }

    rs_map = {r["symbol"]: r for r in rs_data}
    results: list[dict] = []

    for sym, rsd in rs_map.items():
        fund  = fund_map.get(sym, {})
        p_now = rsd["price_now"]
        if not p_now:
            continue

        sma50  = rsd.get("sma50")
        sma200 = rsd.get("sma200")

        # Technical (35)
        tech = rs_pct.get(sym, 0.5) * 20
        if sma50  and p_now > sma50:  tech += 8
        if sma200 and p_now > sma200: tech += 7

        # Valuation (25)
        val = pe_pct.get(sym, 0.5) * 25

        # Dividend (20)
        yield_pct = fund.get("dividend_yield_pct")
        div = 0.0
        if yield_pct and yield_pct >= 3:
            div += min(10.0, yield_pct * 1.5)
        if sym in payout_syms:
            div += 10.0

        # Liquidity (20)
        liq = vol_pct.get(sym, 0.5) * 20

        total = round(min(100.0, max(0.0, tech + val + div + liq)), 1)

        if total >= 80:   cat = "elite"
        elif total >= 60: cat = "strong"
        elif total >= 40: cat = "average"
        else:             cat = "weak"

        results.append({
            "symbol":        sym,
            "name":          rsd["name"],
            "sector":        rsd["sector"],
            "quality_score": total,
            "category":      cat,
            "components": {
                "technical":  round(tech, 1),
                "valuation":  round(val,  1),
                "dividend":   round(div,  1),
                "liquidity":  round(liq,  1),
            },
            "key_metrics": {
                "pe":              fund.get("pe"),
                "eps":             fund.get("eps"),
                "dividend_yield":  yield_pct,
                "rs_percentile":   round(rs_pct.get(sym, 0.5) * 100, 1),
                "avg_vol_20d":     round(rsd["avg_vol_20d"]) if rsd["avg_vol_20d"] else None,
                "above_sma50":     (p_now > sma50)  if sma50  else None,
                "above_sma200":    (p_now > sma200) if sma200 else None,
            },
        })

    results.sort(key=lambda x: x["quality_score"], reverse=True)

    cat_counts: dict[str, int] = {}
    for r in results:
        cat_counts[r["category"]] = cat_counts.get(r["category"], 0) + 1

    return _stamp({
        "universe_size":   len(results),
        "min_volume":      min_volume,
        "methodology":     "technical(35) + valuation(25) + dividend(20) + liquidity(20)",
        "category_counts": cat_counts,
        "top":             results[:top_n],
        "bottom":          list(reversed(results[max(0, len(results) - top_n):])),
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 8 — Opportunity Scanner
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def find_opportunities(min_volume: int = 50000) -> dict:
    """
    AI-curated investment opportunities across five strategies.

    Scans the entire liquid PSX universe and surfaces the best candidate per
    category with a plain-language rationale, key metrics, risks, and a
    confidence score.

    Categories:
      dividend   — highest yield among fundamentally sound stocks
      growth     — strongest sustained multi-period momentum with reasonable PE
      value      — lowest PE with positive earnings
      momentum   — short-term price acceleration above SMA50
      turnaround — down >20% over 12M but recovering in 1M and 3M

    Args:
      min_volume: minimum 20-day avg volume filter (default 50,000)
    """
    with db.get_db() as conn:
        rs_data  = db.get_rs_bulk_data(conn, min_avg_vol=min_volume)
        fund_all = db.get_all_fundamentals_bulk(conn)
        snap_ts  = db.latest_snapshot_ts(conn)

    fund_map = {f["symbol"]: f for f in fund_all}

    # Pre-compute returns + attach fundamentals
    universe: list[dict] = []
    for r in rs_data:
        p = r["price_now"]
        if not p:
            continue
        fund = fund_map.get(r["symbol"], {})
        universe.append({
            **r,
            "ret_1m":   (p / r["price_1m"]  - 1) * 100 if r["price_1m"]  else None,
            "ret_3m":   (p / r["price_3m"]  - 1) * 100 if r["price_3m"]  else None,
            "ret_6m":   (p / r["price_6m"]  - 1) * 100 if r["price_6m"]  else None,
            "ret_12m":  (p / r["price_12m"] - 1) * 100 if r["price_12m"] else None,
            "pe":       fund.get("pe"),
            "eps":      fund.get("eps"),
            "yield_pct": fund.get("dividend_yield_pct"),
        })

    def _make(stock, category, why, metrics, risks, confidence):
        return {
            "symbol":          stock["symbol"],
            "name":            stock["name"],
            "sector":          stock["sector"],
            "price":           round(stock["price_now"], 2),
            "category":        category,
            "why_selected":    why,
            "key_metrics":     metrics,
            "risks":           risks,
            "confidence":      round(min(95.0, max(10.0, confidence)), 1),
            "suggested_tools": [],
        }

    opportunities: dict[str, dict] = {}

    # ── Dividend ──────────────────────────────────────────────────────────
    div_pool = sorted(
        [s for s in universe
         if s["yield_pct"] and s["yield_pct"] >= 4
         and s["pe"] and 0 < s["pe"] < 25
         and s["eps"] and s["eps"] > 0],
        key=lambda x: x["yield_pct"] or 0, reverse=True,
    )
    if div_pool:
        b = div_pool[0]
        opp = _make(
            b, "dividend",
            f"Highest yield ({b['yield_pct']:.1f}%) among profitable stocks with PE {b['pe']:.1f}x",
            {"yield_pct": b["yield_pct"], "pe": b["pe"], "eps": b["eps"],
             "sector": b["sector"]},
            ["Verify multi-year payout consistency",
             "High yields can reflect price distress — check 12M price trend",
             "Ensure EPS covers dividend (payout ratio)"],
            round(min(88, 45 + (b["yield_pct"] or 0) * 3), 1),
        )
        opp["suggested_tools"] = ["get_dividend_profile", "get_fundamentals"]
        opportunities["dividend"] = opp

    # ── Growth ────────────────────────────────────────────────────────────
    growth_pool = sorted(
        [s for s in universe
         if s["ret_12m"] and s["ret_12m"] > 25
         and s["ret_3m"]  and s["ret_3m"]  > 5
         and s["ret_1m"]  and s["ret_1m"]  > 0
         and s["pe"] and 0 < s["pe"] < 50
         and s["eps"] and s["eps"] > 0],
        key=lambda x: (x["ret_12m"] or 0) * 0.5 + (x["ret_3m"] or 0) * 0.5,
        reverse=True,
    )
    if growth_pool:
        b = growth_pool[0]
        opp = _make(
            b, "growth",
            f"Consistent growth across timeframes: +{b['ret_1m']:.1f}% (1M), "
            f"+{b['ret_3m']:.1f}% (3M), +{b['ret_12m']:.1f}% (12M) with PE {b['pe']:.1f}x",
            {"ret_1m": round(b["ret_1m"], 1), "ret_3m": round(b["ret_3m"], 1),
             "ret_12m": round(b["ret_12m"], 1), "pe": b["pe"], "eps": b["eps"]},
            ["Momentum can reverse — check if news-driven",
             "Verify sustainable earnings with get_growth_profile()",
             "Entry timing matters — use scan_breakouts() to time"],
            round(min(85, 40 + (b["ret_12m"] or 0) * 0.4 + (b["ret_3m"] or 0) * 0.6), 1),
        )
        opp["suggested_tools"] = ["get_growth_profile", "scan_breakouts", "get_technical_signals"]
        opportunities["growth"] = opp

    # ── Value ─────────────────────────────────────────────────────────────
    value_pool = sorted(
        [s for s in universe
         if s["pe"] and 0 < s["pe"] < 8
         and s["eps"] and s["eps"] > 0
         and s["ret_12m"] and s["ret_12m"] > -40],  # not in freefall
        key=lambda x: x["pe"] or 999,
    )
    if value_pool:
        b = value_pool[0]
        opp = _make(
            b, "value",
            f"Low PE {b['pe']:.1f}x with positive EPS {b['eps']:.2f} — potential deep value",
            {"pe": b["pe"], "eps": b["eps"], "yield_pct": b.get("yield_pct"),
             "ret_12m": round(b["ret_12m"], 1) if b["ret_12m"] is not None else None,
             "sector": b["sector"]},
            ["Low PE can reflect structural headwinds or poor growth",
             "Catalyst needed for re-rating — check get_recent_announcements()",
             "Verify no hidden liabilities with get_fundamentals()"],
            round(min(78, 75 - (b["pe"] or 8) * 3), 1),
        )
        opp["suggested_tools"] = ["get_fundamentals", "get_growth_profile", "get_recent_announcements"]
        opportunities["value"] = opp

    # ── Momentum ─────────────────────────────────────────────────────────
    mom_pool = sorted(
        [s for s in universe
         if s["ret_1m"] and s["ret_1m"] > 5
         and s["ret_3m"] and s["ret_3m"] > 12
         and s.get("sma50") and s["price_now"] > s["sma50"]
         and s["ret_12m"] and s["ret_12m"] > 0],
        key=lambda x: (x["ret_1m"] or 0) * 0.4 + (x["ret_3m"] or 0) * 0.6,
        reverse=True,
    )
    if mom_pool:
        b = mom_pool[0]
        above_200 = b.get("sma200") and b["price_now"] > b["sma200"]
        opp = _make(
            b, "momentum",
            f"Price acceleration: +{b['ret_1m']:.1f}% (1M), +{b['ret_3m']:.1f}% (3M). "
            f"Above SMA50{' and SMA200' if above_200 else ''}.",
            {"ret_1m": round(b["ret_1m"], 1), "ret_3m": round(b["ret_3m"], 1),
             "ret_12m": round(b["ret_12m"], 1) if b["ret_12m"] is not None else None,
             "above_sma200": above_200},
            ["Do not chase — enter on pullbacks to SMA50",
             "Set stop-loss below SMA50",
             "Momentum reverses fast if market sentiment shifts"],
            round(min(80, 35 + (b["ret_1m"] or 0) * 1.5 + (b["ret_3m"] or 0) * 0.8), 1),
        )
        opp["suggested_tools"] = ["scan_breakouts", "get_technical_signals", "scan_accumulation"]
        opportunities["momentum"] = opp

    # ── Turnaround ───────────────────────────────────────────────────────
    turn_pool = sorted(
        [s for s in universe
         if s["ret_12m"] and s["ret_12m"] < -20
         and s["ret_3m"]  and s["ret_3m"]  > 5
         and s["ret_1m"]  and s["ret_1m"]  > 2
         and s["eps"] and s["eps"] > 0],
        key=lambda x: (x["ret_3m"] or 0) + (x["ret_1m"] or 0) * 0.5,
        reverse=True,
    )
    if turn_pool:
        b = turn_pool[0]
        opp = _make(
            b, "turnaround",
            f"Recovery in progress: down {b['ret_12m']:.1f}% over 12M but rebounding "
            f"+{b['ret_3m']:.1f}% (3M) and +{b['ret_1m']:.1f}% (1M). Positive EPS.",
            {"ret_1m": round(b["ret_1m"], 1), "ret_3m": round(b["ret_3m"], 1),
             "ret_12m": round(b["ret_12m"], 1), "pe": b["pe"], "eps": b["eps"]},
            ["High risk — turnarounds require a confirmed catalyst",
             "Check announcements for management change / restructuring",
             "Downtrend may resume — use tight stop-loss"],
            round(min(62, 30 + (b["ret_3m"] or 0) * 1.2 + (b["ret_1m"] or 0) * 0.8), 1),
        )
        opp["suggested_tools"] = [
            "get_recent_announcements", "get_technical_signals", "get_growth_profile"
        ]
        opportunities["turnaround"] = opp

    return _stamp({
        "universe_scanned":    len(universe),
        "min_volume":          min_volume,
        "opportunities_found": len(opportunities),
        "opportunities":       opportunities,
        "disclaimer": (
            "Screening results only — not investment advice. "
            "Always verify with fundamental analysis and assess your risk tolerance."
        ),
    }, snap_ts)


# ─────────────────────────────────────────────────────────────────────────────
# FEATURE 9 — Data Integrity Report
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def data_integrity_report() -> dict:
    """
    Comprehensive database health and data integrity audit.

    Checks five dimensions and returns per-category health scores
    plus a prioritised list of remediation actions.

    Dimensions:
      coverage     — how many equity symbols have OHLCV history
      indicators   — how many symbols are ready for SMA50/SMA200/RSI/MACD
      fundamentals — how many liquid symbols have PE / EPS data
      freshness    — how many symbols have OHLCV data ≤ 7 days old
      sector_map   — how many symbols have a sector assigned

    Grades: excellent (≥90) | good (≥75) | needs_attention (≥50) | poor (<50)
    """
    with db.get_db() as conn:
        snap_ts = db.latest_snapshot_ts(conn)
        stats   = db.get_integrity_stats(conn)

    ohlcv_map      = stats["ohlcv_map"]
    all_equity     = stats["all_equity_syms"]
    total_equity   = stats["total_equity"]
    fund_covered   = stats["fund_covered"]
    no_sector_syms = stats["no_sector_syms"]
    payout_syms    = stats["payout_coverage"]
    stale_cutoff   = stats["stale_cutoff"]

    n_with_data    = len(ohlcv_map)
    no_history     = [s for s in all_equity if s not in ohlcv_map]
    thin           = [s for s, d in ohlcv_map.items() if d["cnt"] < 20]
    partial        = [s for s, d in ohlcv_map.items() if 20 <= d["cnt"] < 200]
    full           = [s for s, d in ohlcv_map.items() if d["cnt"] >= 200]
    stale_ohlcv    = [s for s, d in ohlcv_map.items()
                      if d["latest_ts"] and d["latest_ts"] < stale_cutoff]

    rsi_ready    = sum(1 for d in ohlcv_map.values() if d["cnt"] >= 14)
    macd_ready   = sum(1 for d in ohlcv_map.values() if d["cnt"] >= 26)
    sma50_ready  = sum(1 for d in ohlcv_map.values() if d["cnt"] >= 50)
    sma200_ready = sum(1 for d in ohlcv_map.values() if d["cnt"] >= 200)

    missing_fund = max(0, n_with_data - fund_covered)

    def _pct(num, den): return round(num / max(den, 1) * 100, 1)
    def _grade(s):
        return ("excellent" if s >= 90 else "good" if s >= 75
                else "needs_attention" if s >= 50 else "poor")

    coverage_s     = _pct(n_with_data, total_equity)
    indicator_s    = _pct(sma200_ready, max(n_with_data, 1))
    fundamental_s  = _pct(fund_covered, max(n_with_data, 1))
    freshness_s    = _pct(n_with_data - len(stale_ohlcv), max(n_with_data, 1))
    sector_s       = _pct(total_equity - len(no_sector_syms), max(total_equity, 1))

    overall = round(
        coverage_s    * 0.25 +
        indicator_s   * 0.25 +
        fundamental_s * 0.20 +
        freshness_s   * 0.20 +
        sector_s      * 0.10,
        1,
    )

    # Prioritised remediation
    actions: list[dict] = []
    if len(no_history) > 10:
        actions.append({
            "priority": "high",
            "action":   f"Run backfill for {len(no_history)} equity symbols with no OHLCV history",
            "impact":   "Improves coverage score, unlocks screening for those symbols",
        })
    if len(stale_ohlcv) > 5:
        actions.append({
            "priority": "high",
            "action":   f"{len(stale_ohlcv)} symbols have OHLCV data older than 7 days",
            "impact":   "Check daily collector — run seed_daily_history() or collector loop",
        })
    if missing_fund > 50:
        actions.append({
            "priority": "medium",
            "action":   f"Run fundamentals refresh — {missing_fund} liquid symbols missing PE/EPS",
            "impact":   "Improves valuation scoring and quality rankings",
        })
    if len(no_sector_syms) > 10:
        actions.append({
            "priority": "low",
            "action":   f"{len(no_sector_syms)} symbols lack sector mapping",
            "impact":   "Sector strength engine and screener sector filters are less accurate",
        })
    if payout_syms < 20:
        actions.append({
            "priority": "medium",
            "action":   f"Only {payout_syms} symbols have cash dividend payout history",
            "impact":   "Call collector.refresh_payouts(symbol) for key dividend stocks",
        })

    return _stamp({
        "overall_health_score": overall,
        "overall_grade":        _grade(overall),
        "universe": {
            "total_equity_symbols":   total_equity,
            "with_ohlcv":             n_with_data,
            "no_history":             len(no_history),
            "thin_lt20d":             len(thin),
            "partial_lt200d":         len(partial),
            "full_gte200d":           len(full),
        },
        "indicators": {
            "score":        indicator_s,
            "grade":        _grade(indicator_s),
            "rsi_ready":    rsi_ready,
            "macd_ready":   macd_ready,
            "sma50_ready":  sma50_ready,
            "sma200_ready": sma200_ready,
        },
        "fundamentals": {
            "score":           fundamental_s,
            "grade":           _grade(fundamental_s),
            "covered":         fund_covered,
            "missing":         missing_fund,
            "payout_coverage": payout_syms,
        },
        "freshness": {
            "score":          freshness_s,
            "grade":          _grade(freshness_s),
            "stale_gt7d":     len(stale_ohlcv),
            "stale_examples": stale_ohlcv[:15],
        },
        "sector_mapping": {
            "score":          sector_s,
            "grade":          _grade(sector_s),
            "missing_count":  len(no_sector_syms),
            "examples":       no_sector_syms[:10],
        },
        "remediation": actions,
    }, snap_ts)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import os
    from pathlib import Path as _Path

    # Load .env from project root (PSX_MCP_TOKEN lives there)
    _env = _Path(__file__).parent / ".env"
    if _env.exists():
        from dotenv import load_dotenv
        load_dotenv(_env)

    _transport = os.environ.get("PSX_MCP_TRANSPORT", "stdio").lower()

    if _transport == "http":
        # Auth note: Claude's connector UI only supports OAuth 2.0 client credentials,
        # not custom headers. For a personal tool the ngrok subdomain is the secret —
        # it is randomly assigned and not discoverable. Add OAuth later if needed.
        print("MCP (http) listening on http://0.0.0.0:8001/mcp", flush=True)
        mcp.run(
            transport="http",
            host="0.0.0.0",
            port=8001,
            path="/mcp",
        )
    else:
        mcp.run(transport="stdio")
