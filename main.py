import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any

import pytz
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import collector
import database as db
import indicators as ind

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")

app = FastAPI(title="PSX Dashboard")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

PKT = pytz.timezone("Asia/Karachi")


@app.on_event("startup")
async def startup():
    collector.start()


# ---------------------------------------------------------------------------
# WebSocket manager
# ---------------------------------------------------------------------------

class ConnectionManager:
    def __init__(self):
        self._active: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self._active.append(ws)

    def disconnect(self, ws: WebSocket):
        self._active.discard(ws) if hasattr(self._active, "discard") else None
        try:
            self._active.remove(ws)
        except ValueError:
            pass

    async def broadcast(self, data: Any):
        payload = json.dumps(data)
        dead = []
        for ws in self._active:
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            with db.get_db() as conn:
                rows = db.get_latest_market(conn)
                kse = db.get_kse100_latest(conn)
            payload = {
                "type":   "tick",
                "ts":     int(time.time()),
                "status": collector.market_status(),
                "kse100": kse,
                "market": rows,
            }
            await websocket.send_text(json.dumps(payload, default=str))
            await asyncio.sleep(30)
    except WebSocketDisconnect:
        manager.disconnect(websocket)


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def page_market(request: Request):
    return templates.TemplateResponse("market.html", {"request": request})


@app.get("/stock/{symbol}", response_class=HTMLResponse)
async def page_stock(request: Request, symbol: str):
    symbol = symbol.upper()
    with db.get_db() as conn:
        info = db.get_symbol_info(conn, symbol)
    return templates.TemplateResponse("stock.html", {
        "request": request,
        "symbol":  symbol,
        "name":    info["name"] if info else symbol,
    })


@app.get("/screener", response_class=HTMLResponse)
async def page_screener(request: Request):
    return templates.TemplateResponse("screener.html", {"request": request})


@app.get("/watchlist", response_class=HTMLResponse)
async def page_watchlist(request: Request):
    return templates.TemplateResponse("watchlist.html", {"request": request})


# ---------------------------------------------------------------------------
# API — Market Overview (Page 1)
# ---------------------------------------------------------------------------

@app.get("/api/market-overview")
async def api_market_overview():
    with db.get_db() as conn:
        market     = db.get_latest_market(conn)
        indices    = db.get_all_indices_latest(conn)
        sectors    = db.get_sector_performance(conn)

    # Breadth
    advances  = sum(1 for r in market if r["change_pct"] > 0)
    declines  = sum(1 for r in market if r["change_pct"] < 0)
    unchanged = len(market) - advances - declines

    # Movers
    sorted_chg = sorted(market, key=lambda x: x["change_pct"] or 0)
    top_losers  = sorted_chg[:10]
    top_gainers = list(reversed(sorted_chg[-10:]))
    top_volume  = sorted(market, key=lambda x: x["volume"] or 0, reverse=True)[:10]

    return {
        "status":    collector.market_status(),
        "ts":        int(time.time()),
        "indices":   indices,
        "breadth":   {"advances": advances, "declines": declines, "unchanged": unchanged},
        "sectors":   sectors,
        "gainers":   top_gainers,
        "losers":    top_losers,
        "volume":    top_volume,
    }


@app.get("/api/kse100/chart")
async def api_kse100_chart():
    today_ts = collector.today_open_ts()
    with db.get_db() as conn:
        intraday = db.get_kse100_intraday(conn, today_ts)
        hist_raw = db.get_daily_ohlcv(conn, "KSE100", limit=365)

    intraday_out = [{"time": r["ts"], "value": r["value"]} for r in intraday]

    hist_out = [
        {"time": r["date_ts"], "value": r["close"]}
        for r in hist_raw
    ]

    return {"intraday": intraday_out, "history": hist_out}


# ---------------------------------------------------------------------------
# API — Stock Detail (Page 2)
# ---------------------------------------------------------------------------

@app.get("/api/stock/{symbol}")
async def api_stock(symbol: str):
    symbol = symbol.upper()
    with db.get_db() as conn:
        info    = db.get_symbol_info(conn, symbol)
        today_snap = db.get_intraday_snapshots(conn, symbol, collector.today_open_ts())
        latest_mkt = db.get_latest_market(conn)

    latest = next((r for r in latest_mkt if r["symbol"] == symbol), None)

    # Ensure daily history is seeded (lazy)
    import threading
    def _seed():
        collector.seed_daily_history(symbol)
    threading.Thread(target=_seed, daemon=True).start()

    with db.get_db() as conn:
        daily = db.get_daily_ohlcv(conn, symbol, limit=500)

    candles_daily = [
        {"time": r["date_ts"], "open": r["open"], "high": r["open"],
         "low": r["open"], "close": r["close"], "volume": r["volume"]}
        for r in daily
    ]

    # Bucket intraday snapshots into ~5-min candles
    candles_intraday = _bucket_intraday(today_snap, bucket_secs=300)

    return {
        "symbol":   symbol,
        "info":     dict(info) if info else {},
        "latest":   latest,
        "candles":  {"1D": candles_intraday, "daily": candles_daily},
        "daily":    daily,
    }


def _bucket_intraday(snaps: list[dict], bucket_secs: int = 300) -> list[dict]:
    if not snaps:
        return []
    from collections import defaultdict
    buckets: dict[int, list] = defaultdict(list)
    for s in snaps:
        bucket = (s["ts"] // bucket_secs) * bucket_secs
        buckets[bucket].append(s)
    result = []
    for t in sorted(buckets):
        grp = buckets[t]
        result.append({
            "time":   t,
            "open":   grp[0]["open"],
            "high":   max(g["high"] for g in grp if g["high"]),
            "low":    min(g["low"]  for g in grp if g["low"]),
            "close":  grp[-1]["close"],
            "volume": sum(g["volume"] for g in grp),
        })
    return result


@app.get("/api/stock/{symbol}/indicators")
async def api_indicators(symbol: str, types: str = "rsi,macd,sma50,sma200"):
    symbol = symbol.upper()
    type_list = [t.strip() for t in types.split(",")]
    data = ind.get_indicators(symbol, type_list)
    return data


@app.get("/api/stock/{symbol}/history")
async def api_stock_history(symbol: str):
    """Ensure EOD history is fetched and return it."""
    symbol = symbol.upper()
    collector.seed_daily_history(symbol)
    with db.get_db() as conn:
        records = db.get_daily_ohlcv(conn, symbol, limit=500)
    return records


# ---------------------------------------------------------------------------
# API — Screener (Page 3)
# ---------------------------------------------------------------------------

@app.get("/api/screener")
async def api_screener(
    pe_max:          float | None = None,
    change_pct_min:  float | None = None,
    change_pct_max:  float | None = None,
    volume_min:      int   | None = None,
    rsi_min:         float | None = None,
    rsi_max:         float | None = None,
    above_sma50:     bool  | None = None,
):
    with db.get_db() as conn:
        market = db.get_latest_market(conn)

    if change_pct_min is not None:
        market = [r for r in market if (r["change_pct"] or 0) >= change_pct_min]
    if change_pct_max is not None:
        market = [r for r in market if (r["change_pct"] or 0) <= change_pct_max]
    if volume_min is not None:
        market = [r for r in market if (r["volume"] or 0) >= volume_min]

    # RSI and SMA50 require loading indicator data — compute for filtered set
    if rsi_min is not None or rsi_max is not None or above_sma50 is not None:
        symbols = [r["symbol"] for r in market]
        enriched = []
        for row in market:
            sym = row["symbol"]
            idata = ind.get_indicators(sym, ["rsi", "sma50"])
            rsi_val = idata.get("rsi", [{}])[-1].get("value") if idata.get("rsi") else None
            sma50_val = idata.get("sma50", [{}])[-1].get("value") if idata.get("sma50") else None
            if rsi_min is not None and (rsi_val is None or rsi_val < rsi_min):
                continue
            if rsi_max is not None and (rsi_val is None or rsi_val > rsi_max):
                continue
            if above_sma50 is not None:
                cur = row.get("current") or 0
                if above_sma50 and (sma50_val is None or cur < sma50_val):
                    continue
                if not above_sma50 and (sma50_val is None or cur > sma50_val):
                    continue
            enriched.append({**row, "rsi": rsi_val, "sma50": sma50_val})
        return enriched

    return market


# ---------------------------------------------------------------------------
# API — Watchlist (Page 4)
# ---------------------------------------------------------------------------

@app.get("/api/watchlist")
async def api_watchlist():
    with db.get_db() as conn:
        symbols = db.get_watchlist(conn)
        market  = db.get_latest_market(conn)

    mkt_map = {r["symbol"]: r for r in market}
    results = []
    for sym in symbols:
        row = mkt_map.get(sym, {"symbol": sym})
        # Signal badges
        signals = _compute_signals(sym, row)
        results.append({**row, "signals": signals})
    return results


def _compute_signals(symbol: str, latest: dict) -> list[str]:
    signals = []
    try:
        idata = ind.get_indicators(symbol, ["sma50", "sma200"])

        # MA crossover signal
        sma50_series  = idata.get("sma50",  [])
        sma200_series = idata.get("sma200", [])
        if len(sma50_series) >= 2 and len(sma200_series) >= 2:
            s50_prev  = sma50_series[-2]["value"]
            s50_cur   = sma50_series[-1]["value"]
            s200_prev = sma200_series[-2]["value"]
            s200_cur  = sma200_series[-1]["value"]
            if s50_prev <= s200_prev and s50_cur > s200_cur:
                signals.append("golden_cross")
            elif s50_prev >= s200_prev and s50_cur < s200_cur:
                signals.append("death_cross")
    except Exception:
        pass

    # Volume spike >2x average
    try:
        with db.get_db() as conn:
            rows = db.get_daily_ohlcv(conn, symbol, limit=30)
        if rows:
            avg_vol = sum(r["volume"] for r in rows) / len(rows)
            cur_vol = latest.get("volume") or 0
            if avg_vol > 0 and cur_vol > 2 * avg_vol:
                signals.append("volume_spike")
    except Exception:
        pass

    # Daily move >3%
    chg = abs(latest.get("change_pct") or 0)
    if chg >= 3:
        signals.append("big_move")

    return signals


@app.post("/api/watchlist/{symbol}")
async def add_watchlist(symbol: str):
    symbol = symbol.upper()
    with db.get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO watchlist(symbol, added_ts) VALUES(?,?)",
            (symbol, int(time.time()))
        )
    return {"ok": True}


@app.delete("/api/watchlist/{symbol}")
async def remove_watchlist(symbol: str):
    symbol = symbol.upper()
    with db.get_db() as conn:
        conn.execute("DELETE FROM watchlist WHERE symbol=?", (symbol,))
    return {"ok": True}


# ---------------------------------------------------------------------------
# API — Symbol search
# ---------------------------------------------------------------------------

@app.get("/api/symbols")
async def api_symbols(q: str = ""):
    with db.get_db() as conn:
        all_syms = db.get_all_symbols(conn)
    q = q.upper()
    if q:
        all_syms = [s for s in all_syms if q in s["symbol"] or q in (s["name"] or "").upper()]
    return all_syms[:50]
