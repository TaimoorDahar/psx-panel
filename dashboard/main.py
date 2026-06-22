"""PSX Dashboard — FastAPI backend."""
from __future__ import annotations

import asyncio
import math
import sys
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# Add parent dir so we can import database, indicators, collector
sys.path.insert(0, str(Path(__file__).parent.parent))
import database as _db
import indicators as _ind
import collector as _collector
import verify as _verify
from collector import market_status, today_open_ts

STATIC = Path(__file__).parent / "static"
_executor = ThreadPoolExecutor(max_workers=8)

app = FastAPI(title="PSX Dashboard", docs_url="/docs")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ── helpers ───────────────────────────────────────────────────────────────────

async def run(fn, *args, **kwargs):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_executor, lambda: fn(*args, **kwargs))


def _with_db(fn, *args, **kwargs):
    with _db.get_db() as conn:
        return fn(conn, *args, **kwargs)


def ts_to_date(ts: int) -> str:
    import pytz
    PKT = pytz.timezone("Asia/Karachi")
    return datetime.fromtimestamp(ts, tz=PKT).strftime("%Y-%m-%d")


def safe(v):
    if v is None:
        return None
    try:
        f = float(v)
        return None if math.isnan(f) else round(f, 4)
    except (TypeError, ValueError):
        return None


# ── WebSocket connection manager ──────────────────────────────────────────────

class _Manager:
    def __init__(self):
        self._sockets: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self._sockets.append(ws)

    def disconnect(self, ws: WebSocket):
        try:
            self._sockets.remove(ws)
        except ValueError:
            pass

    async def broadcast(self, payload: dict):
        dead: list[WebSocket] = []
        for ws in list(self._sockets):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


_mgr = _Manager()


# ── page routes ───────────────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
async def page_index():
    return FileResponse(STATIC / "index.html")

@app.get("/screener", include_in_schema=False)
async def page_screener():
    return FileResponse(STATIC / "screener.html")

@app.get("/watchlist", include_in_schema=False)
async def page_watchlist():
    return FileResponse(STATIC / "watchlist.html")

@app.get("/stock/{symbol}", include_in_schema=False)
async def page_stock(symbol: str):
    return FileResponse(STATIC / "stock.html")


# ── API: status ───────────────────────────────────────────────────────────────

@app.get("/api/status")
async def api_status():
    status = await run(market_status)
    return {"status": status, "ts": int(_time.time())}


# ── API: health (data quality, quick mode for dashboard badge) ────────────────

_health_cache: dict = {"ts": 0, "data": None}
_HEALTH_TTL = 120   # re-run at most every 2 minutes


@app.get("/api/health")
async def api_health(full: bool = False):
    """
    Returns overall data quality status (green/yellow/red).
    ?full=true runs the live price re-fetch as well (takes a few seconds).
    Results are cached for 2 minutes.
    """
    now = _time.time()
    if now - _health_cache["ts"] < _HEALTH_TTL and _health_cache["data"]:
        return _health_cache["data"]
    data = await run(_verify.run_all, not full)   # quick=True unless full requested
    _health_cache["ts"]   = now
    _health_cache["data"] = data
    return data


# ── API: overview ─────────────────────────────────────────────────────────────

@app.get("/api/overview")
async def api_overview():
    market  = await run(_with_db, _db.get_latest_market)
    kse     = await run(_with_db, _db.get_kse100_latest)
    indices = await run(_with_db, _db.get_all_indices_latest)
    status  = await run(market_status)

    advances = sum(1 for r in market if (r.get("change_pct") or 0) > 0)
    declines  = sum(1 for r in market if (r.get("change_pct") or 0) < 0)

    return {
        "kse100":        kse,
        "indices":       indices,
        "total":         len(market),
        "advances":      advances,
        "declines":      declines,
        "unchanged":     len(market) - advances - declines,
        "market_status": status,
    }


@app.get("/api/kse100/intraday")
async def api_kse100_intraday():
    start = await run(today_open_ts)
    rows  = await run(_with_db, _db.get_kse100_intraday, start)
    return {"data": [{"time": r["ts"], "value": r["value"]} for r in rows]}


@app.get("/api/sectors")
async def api_sectors():
    rows = await run(_with_db, _db.get_sector_performance)
    return {"data": rows}


@app.get("/api/movers")
async def api_movers(
    type: str = Query("gainers", pattern="^(gainers|losers|volume)$"),
    n:    int  = Query(10, ge=1, le=50),
):
    market = await run(_with_db, _db.get_latest_market)
    key_fn = {
        "gainers": lambda r: -(r.get("change_pct") or 0),
        "losers":  lambda r:  (r.get("change_pct") or 0),
        "volume":  lambda r: -(r.get("volume") or 0),
    }[type]
    return {"data": sorted(market, key=key_fn)[:n]}


# ── API: stock ────────────────────────────────────────────────────────────────

_TF_DAYS = {"1D": 1, "1W": 7, "1M": 30, "3M": 90, "1Y": 365, "ALL": 9999}


@app.get("/api/stock/{symbol}")
async def api_stock_quote(symbol: str):
    symbol = symbol.upper()
    market = await run(_with_db, _db.get_latest_market)
    info   = await run(_with_db, _db.get_symbol_info, symbol)
    snap   = next((r for r in market if r.get("symbol") == symbol), None)
    if not snap and not info:
        raise HTTPException(404, f"Symbol '{symbol}' not found")
    return {**(info or {}), **(snap or {}), "symbol": symbol}


@app.get("/api/stock/{symbol}/intraday")
async def api_stock_intraday(symbol: str):
    start = await run(today_open_ts)
    rows  = await run(_with_db, _db.get_intraday_snapshots, symbol.upper(), start)
    data  = [
        {"time": r["ts"], "open": r["open"], "high": r["high"],
         "low": r["low"], "close": r["close"], "volume": r["volume"]}
        for r in rows
    ]
    return {"data": data}


@app.get("/api/stock/{symbol}/history")
async def api_stock_history(symbol: str, tf: str = Query("1M")):
    days = _TF_DAYS.get(tf, 30)
    rows = await run(_with_db, _db.get_daily_ohlcv, symbol.upper(),
                     days if days < 9999 else 500)
    data = []
    for r in rows:
        o, c = r.get("open"), r.get("close")
        data.append({
            "time":   ts_to_date(r["date_ts"]),
            "open":   o,
            "high":   max(o, c) if (o and c) else (c or o),
            "low":    min(o, c) if (o and c) else (c or o),
            "close":  c,
            "volume": r.get("volume"),
        })
    return {"data": data, "tf": tf}


@app.get("/api/stock/{symbol}/indicators")
async def api_stock_indicators(
    symbol: str,
    types:  str = Query("rsi,macd,sma50,sma200,bb"),
):
    type_list = [t.strip() for t in types.split(",") if t.strip()]
    result    = await run(_ind.get_indicators, symbol.upper(), type_list)
    for rows in result.values():
        for row in rows:
            if "time" in row:
                row["time"] = ts_to_date(row["time"])
    return result


@app.get("/api/stock/{symbol}/announcements")
async def api_stock_announcements(symbol: str, days: int = Query(90, ge=1, le=365)):
    sym      = symbol.upper()
    since_ts = int(_time.time()) - days * 86400

    def _fetch():
        # On first visit (nothing in DB) do a synchronous scrape so page isn't empty
        with _db.get_db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM announcements WHERE symbol=?", (sym,)
            ).fetchone()[0]
        if count == 0:
            try:
                import scraper as _scraper
                _scraper.scrape_company(sym)
            except Exception:
                pass
        with _db.get_db() as conn:
            return _db.get_announcements(conn, sym, since_ts, limit=30)

    rows = await run(_fetch)
    data = [
        {
            "date":            ts_to_date(r["date_ts"]),
            "type":            r.get("ann_type") or "other",
            "title":           r.get("title") or "",
            "doc_id":          r.get("doc_id"),
            "pdf_url":         r.get("pdf_url"),
            "pdf_text":        r.get("pdf_text"),
            "pdf_text_status": r.get("pdf_text_status"),
        }
        for r in rows
    ]
    return {"data": data}


@app.get("/api/stock/{symbol}/fundamentals")
async def api_stock_fundamentals(symbol: str):
    sym = symbol.upper()

    def _fetch():
        from collections import defaultdict
        with _db.get_db() as conn:
            fund    = _db.get_fundamentals(conn, sym) or {}
            history = _db.get_daily_ohlcv(conn, sym, 260)
            payouts = _db.get_payouts(conn, sym, limit=15)

        high_52w = low_52w = None
        if history:
            closes = [r["close"] for r in history if r.get("close")]
            if closes:
                high_52w = round(max(closes), 2)
                low_52w  = round(min(closes), 2)

        last_payout = None
        if payouts:
            p = payouts[0]
            last_payout = {
                "amount":  p.get("amount_pct"),
                "type":    p.get("payout_type"),
                "ex_date": p.get("book_from"),
                "period":  p.get("period_end"),
            }

        cash_by_year  = defaultdict(float)
        bonus_by_year = defaultdict(float)
        for p in payouts:
            pe  = p.get("period_end") or ""
            yr  = int(pe[:4]) if len(pe) >= 4 and pe[:4].isdigit() else None
            if yr is None:
                continue
            amt = p.get("amount_pct") or 0
            pt  = p.get("payout_type") or ""
            if pt == "cash":
                cash_by_year[yr]  += amt
            elif pt == "bonus":
                bonus_by_year[yr] += amt

        years = sorted(set(list(cash_by_year) + list(bonus_by_year)), reverse=True)
        payout_history = [
            {
                "year":       yr,
                "cash_total": round(cash_by_year[yr],  2) if yr in cash_by_year  else None,
                "bonus_pct":  round(bonus_by_year[yr], 2) if yr in bonus_by_year else None,
            }
            for yr in years[:6]
        ]

        return {
            "pe":                safe(fund.get("pe")),
            "eps":               safe(fund.get("eps")),
            "market_cap_pkr_mn": safe(fund.get("market_cap_pkr_mn")),
            "dividend_yield_pct": safe(fund.get("dividend_yield_pct")),
            "shares_outstanding": fund.get("shares_outstanding"),
            "free_float_pct":    safe(fund.get("free_float_pct")),
            "range_52w":         {"high": high_52w, "low": low_52w} if high_52w else None,
            "last_payout":       last_payout,
            "payout_history":    payout_history,
        }

    return await run(_fetch)


# ── API: screener (with 5-min cache) ─────────────────────────────────────────

_scr: dict = {"ts": 0, "base": []}
_SCR_TTL   = 300


def _build_screener_base() -> list[dict]:
    import pandas as pd
    with _db.get_db() as conn:
        market   = _db.get_latest_market(conn)
        all_syms = [r["symbol"] for r in _db.get_all_symbols(conn)]

    enriched = {r["symbol"]: {**r, "rsi": None, "ma50": None, "above_ma50": None}
                for r in market}

    for sym in all_syms:
        if sym not in enriched:
            continue
        try:
            with _db.get_db() as conn:
                records = _db.get_daily_ohlcv(conn, sym, 220)
            if len(records) < 30:
                continue
            closes  = pd.Series([r["close"] for r in records], dtype=float)
            rsi_s   = _ind.compute_rsi(closes)
            ma50_s  = _ind.compute_sma(closes, 50)
            rsi_val  = safe(rsi_s.iloc[-1])
            ma50_val = safe(ma50_s.iloc[-1])
            price    = enriched[sym].get("current")
            enriched[sym]["rsi"]      = rsi_val
            enriched[sym]["ma50"]     = ma50_val
            enriched[sym]["above_ma50"] = bool(price and ma50_val and price > ma50_val)
        except Exception:
            pass

    return list(enriched.values())


@app.get("/api/screener")
async def api_screener(
    pe_max:         float | None = Query(None),
    pe_min:         float | None = Query(None),
    div_yield_min:  float | None = Query(None),
    vol_min:        int   | None = Query(None),
    change_pct_min: float | None = Query(None),
    change_pct_max: float | None = Query(None),
    rsi_min:        float | None = Query(None),
    rsi_max:        float | None = Query(None),
    ma50:           str   | None = Query(None),
    sort:           str          = Query("symbol"),
    dir:            str          = Query("asc"),
):
    now = _time.time()
    if now - _scr["ts"] > _SCR_TTL or not _scr["base"]:
        _scr["base"] = await run(_build_screener_base)
        _scr["ts"]   = now

    def num(r, k):
        v = r.get(k)
        return float(v) if v is not None else None

    def keep(r) -> bool:
        checks = [
            (pe_min,         lambda: num(r, "pe_ratio"),  lambda v, t: v >= t),
            (pe_max,         lambda: num(r, "pe_ratio"),  lambda v, t: v <= t),
            (div_yield_min,  lambda: num(r, "div_yield"), lambda v, t: v >= t),
            (vol_min,        lambda: num(r, "volume"),    lambda v, t: v >= t),
            (change_pct_min, lambda: num(r, "change_pct"),lambda v, t: v >= t),
            (change_pct_max, lambda: num(r, "change_pct"),lambda v, t: v <= t),
            (rsi_min,        lambda: num(r, "rsi"),       lambda v, t: v >= t),
            (rsi_max,        lambda: num(r, "rsi"),       lambda v, t: v <= t),
        ]
        for threshold, get_val, cmp in checks:
            if threshold is None:
                continue
            v = get_val()
            if v is None or not cmp(v, threshold):
                return False
        if ma50 == "above" and not r.get("above_ma50"):
            return False
        if ma50 == "below" and r.get("above_ma50") is not False:
            return False
        return True

    rows = [r for r in _scr["base"] if keep(r)]
    valid_sorts = {"symbol", "current", "change_pct", "volume", "rsi"}
    sk = sort if sort in valid_sorts else "symbol"
    rows.sort(
        key=lambda r: (r.get(sk) or 0) if sk != "symbol" else (r.get("symbol") or ""),
        reverse=(dir == "desc"),
    )
    return {"data": rows, "count": len(rows)}


# ── API: watchlist ────────────────────────────────────────────────────────────

def _compute_signals(snap: dict, records: list[dict]) -> list[str]:
    import pandas as pd
    signals = []
    if len(records) < 22:
        return signals
    closes  = pd.Series([r["close"] for r in records], dtype=float)
    if len(closes) >= 51:
        ma50 = closes.rolling(50).mean()
        if closes.iloc[-2] < ma50.iloc[-2] and closes.iloc[-1] >= ma50.iloc[-1]:
            signals.append("MA50 ↑")
        elif closes.iloc[-2] > ma50.iloc[-2] and closes.iloc[-1] <= ma50.iloc[-1]:
            signals.append("MA50 ↓")
    if len(records) >= 21:
        vols    = pd.Series([r["volume"] or 0 for r in records], dtype=float)
        avg_vol = vols.iloc[-21:-1].mean()
        if avg_vol > 0 and (snap.get("volume") or 0) > 2 * avg_vol:
            signals.append("Vol 2×")
    pct = snap.get("change_pct") or 0
    if abs(pct) > 3:
        signals.append(f"{'+'if pct>0 else ''}{pct:.1f}%")
    return signals


def _watchlist_with_quotes() -> list[dict]:
    with _db.get_db() as conn:
        symbols = _db.get_watchlist(conn)
        market  = _db.get_latest_market(conn)
    snap_by_sym = {r["symbol"]: r for r in market}
    result = []
    for sym in symbols:
        snap = snap_by_sym.get(sym, {"symbol": sym})
        try:
            with _db.get_db() as conn:
                records = _db.get_daily_ohlcv(conn, sym, 220)
            sigs = _compute_signals(snap, records)
        except Exception:
            sigs = []
        result.append({**snap, "symbol": sym, "signals": sigs})
    return result


@app.get("/api/watchlist")
async def api_get_watchlist():
    data   = await run(_watchlist_with_quotes)
    status = await run(market_status)
    return {"data": data, "market_status": status}


@app.post("/api/watchlist")
async def api_add_watchlist(body: dict):
    symbol = str(body.get("symbol", "")).upper().strip()
    if not symbol:
        raise HTTPException(400, "symbol required")
    ts = int(_time.time())
    def _add():
        with _db.get_db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO watchlist(symbol, added_ts) VALUES(?,?)",
                (symbol, ts),
            )
    await run(_add)
    return {"ok": True, "symbol": symbol}


@app.delete("/api/watchlist/{symbol}")
async def api_remove_watchlist(symbol: str):
    sym = symbol.upper()
    def _del():
        with _db.get_db() as conn:
            conn.execute("DELETE FROM watchlist WHERE symbol=?", (sym,))
    await run(_del)
    return {"ok": True}


# ── WebSocket broadcast ───────────────────────────────────────────────────────

@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    await _mgr.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        _mgr.disconnect(ws)


async def _broadcast_loop():
    while True:
        await asyncio.sleep(60)
        if not _mgr._sockets:
            continue
        try:
            status = await run(market_status)
            market = await run(_with_db, _db.get_latest_market)
            kse    = await run(_with_db, _db.get_kse100_latest)
            await _mgr.broadcast({
                "type":   "prices",
                "status": status,
                "kse100": kse,
                "data":   market,
            })
        except Exception as e:
            print(f"[ws] broadcast error: {e}")


@app.on_event("startup")
async def _startup():
    _db.init_db()
    _collector.start()          # spin up data collector thread
    asyncio.create_task(_broadcast_loop())
    print("[psx] Dashboard ready → http://localhost:8000")


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        app_dir=str(Path(__file__).parent),
    )
