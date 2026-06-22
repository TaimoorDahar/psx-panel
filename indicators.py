"""Server-side technical indicators using pandas."""
import numpy as np
import pandas as pd

import database as db


def _closes(records: list[dict]) -> pd.Series:
    return pd.Series([r["close"] for r in records], dtype=float)


def compute_rsi(closes: pd.Series, period: int = 14) -> pd.Series:
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).round(2)


def compute_macd(closes: pd.Series, fast=12, slow=26, signal=9):
    ema_f = closes.ewm(span=fast, adjust=False).mean()
    ema_s = closes.ewm(span=slow, adjust=False).mean()
    macd = (ema_f - ema_s).round(4)
    sig = macd.ewm(span=signal, adjust=False).mean().round(4)
    hist = (macd - sig).round(4)
    return macd, sig, hist


def compute_sma(closes: pd.Series, period: int) -> pd.Series:
    return closes.rolling(period).mean().round(4)


def compute_bb(closes: pd.Series, period: int = 20, num_std: float = 2.0):
    ma = closes.rolling(period).mean()
    std = closes.rolling(period).std()
    return (ma + num_std * std).round(4), ma.round(4), (ma - num_std * std).round(4)


def get_indicators(symbol: str, types: list[str]) -> dict:
    """Return requested indicators for a symbol.

    types can include: 'rsi', 'macd', 'sma50', 'sma200', 'bb'
    Returns dict of {indicator_name: [{time, value, ...}]}
    """
    with db.get_db() as conn:
        records = db.get_daily_ohlcv(conn, symbol, limit=500)

    if len(records) < 30:
        return {}

    closes = _closes(records)
    timestamps = [r["date_ts"] for r in records]
    result = {}

    if "rsi" in types:
        rsi = compute_rsi(closes)
        result["rsi"] = [
            {"time": t, "value": v}
            for t, v in zip(timestamps, rsi.tolist())
            if v is not None and not (isinstance(v, float) and np.isnan(v))
        ]

    if "macd" in types:
        macd, sig, hist = compute_macd(closes)
        result["macd"] = [
            {"time": t, "macd": m, "signal": s, "histogram": h}
            for t, m, s, h in zip(timestamps, macd.tolist(), sig.tolist(), hist.tolist())
            if not any(isinstance(x, float) and np.isnan(x) for x in [m, s, h])
        ]

    if "sma50" in types:
        sma = compute_sma(closes, 50)
        result["sma50"] = [
            {"time": t, "value": v}
            for t, v in zip(timestamps, sma.tolist())
            if v is not None and not (isinstance(v, float) and np.isnan(v))
        ]

    if "sma200" in types:
        sma = compute_sma(closes, 200)
        result["sma200"] = [
            {"time": t, "value": v}
            for t, v in zip(timestamps, sma.tolist())
            if v is not None and not (isinstance(v, float) and np.isnan(v))
        ]

    if "bb" in types:
        upper, mid, lower = compute_bb(closes)
        result["bb"] = [
            {"time": t, "upper": u, "mid": m, "lower": lo}
            for t, u, m, lo in zip(timestamps, upper.tolist(), mid.tolist(), lower.tolist())
            if not any(isinstance(x, float) and np.isnan(x) for x in [u, m, lo])
        ]

    return result
