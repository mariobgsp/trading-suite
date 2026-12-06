from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(window=period, min_periods=period).mean()

def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def atr(df: pd.DataFrame, period: int=14) -> pd.Series:
    high = df['High']
    low = df['Low']
    prev_close = df['Close'].shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return true_range.rolling(window=period, min_periods=period).mean()

def rsi(series: pd.Series, period: int=14) -> pd.Series:
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)

def macd(series: pd.Series, fast: int=12, slow: int=26, signal: int=9) -> tuple[pd.Series, pd.Series, pd.Series]:
    ema_fast = ema(series, fast)
    ema_slow = ema(series, slow)
    macd_line = ema_fast - ema_slow
    signal_line = ema(macd_line, signal)
    macd_hist = macd_line - signal_line
    return (macd_line, signal_line, macd_hist)

def stochastic_oscillator(df: pd.DataFrame, k_period: int=14, d_period: int=3, smooth_k: int=3) -> tuple[pd.Series, pd.Series]:
    lowest_low = df['Low'].rolling(k_period).min()
    highest_high = df['High'].rolling(k_period).max()
    raw_k = (df['Close'] - lowest_low) / (highest_high - lowest_low) * 100
    raw_k = raw_k.replace([float('inf'), float('-inf')], 50.0).fillna(50.0)
    k = raw_k.rolling(smooth_k).mean()
    d = k.rolling(d_period).mean()
    return (k, d)

def cmf(df: pd.DataFrame, period: int=20) -> pd.Series:
    mfv = (df['Close'] - df['Low'] - (df['High'] - df['Close'])) / (df['High'] - df['Low']).replace(0, np.nan)
    mf_vol = mfv * df['Volume']
    return mf_vol.rolling(window=period).sum() / df['Volume'].rolling(window=period).sum()

def mfi(df: pd.DataFrame, period: int=14) -> pd.Series:
    tp = (df['High'] + df['Low'] + df['Close']) / 3.0
    raw_mf = tp * df['Volume']
    tp_change = tp.diff()
    pos = raw_mf.where(tp_change > 0, 0.0).rolling(period).sum()
    neg = raw_mf.where(tp_change < 0, 0.0).rolling(period).sum()
    ratio = pos / neg.replace(0, np.nan)
    return 100.0 - 100.0 / (1.0 + ratio)

def ad_line(df: pd.DataFrame) -> pd.Series:
    hl_range = (df['High'] - df['Low']).replace(0, np.nan)
    mfm = (df['Close'] - df['Low'] - (df['High'] - df['Close'])) / hl_range
    mfv = mfm.fillna(0.0) * df['Volume']
    return mfv.cumsum()

def psar(df: pd.DataFrame, af_start: float=0.02, af_step: float=0.02, af_max: float=0.2) -> pd.Series:
    high = df['High'].to_numpy(dtype=float)
    low = df['Low'].to_numpy(dtype=float)
    close = df['Close'].to_numpy(dtype=float)
    n = len(high)
    out = np.full(n, np.nan)
    if n < 2:
        return pd.Series(out, index=df.index)
    sar = low[0]
    ep = high[0]
    af = af_start
    trend = 1
    out[0] = sar
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if trend == 1:
            if i >= 2:
                sar = min(sar, low[i - 2])
            sar = min(sar, low[i - 1])
            if low[i] < sar:
                trend = -1
                sar = ep
                ep = low[i]
                af = af_start
            elif high[i] > ep:
                ep = high[i]
                af = min(af + af_step, af_max)
        else:
            if i >= 2:
                sar = max(sar, high[i - 2])
            sar = max(sar, high[i - 1])
            if high[i] > sar:
                trend = 1
                sar = ep
                ep = high[i]
                af = af_start
            elif low[i] < ep:
                ep = low[i]
                af = min(af + af_step, af_max)
        out[i] = sar
    return pd.Series(out, index=df.index)

def obv(df: pd.DataFrame) -> pd.Series:
    close = df['Close']
    volume = df['Volume']
    direction = close.diff().apply(lambda x: 1 if x > 0 else -1 if x < 0 else 0)
    return (volume * direction).cumsum()

def vwap(df: pd.DataFrame, period: int=20) -> pd.Series:
    typical_price = (df['High'] + df['Low'] + df['Close']) / 3
    vol = df['Volume']
    tp_vol = typical_price * vol
    cum_tp_vol = tp_vol.rolling(period).sum()
    cum_vol = vol.rolling(period).sum()
    return cum_tp_vol / cum_vol.replace(0, float('nan'))




def _clean_series(s: pd.Series) -> list[Any]:
    """Round a float series to 4dp, mapping NaN/None/inf to None (vectorized)."""
    num = pd.to_numeric(s, errors="coerce")
    if not isinstance(num, pd.Series):
        return [None] * len(s)
    arr = np.array(num, dtype=float, copy=True)
    mask = ~np.isfinite(arr)
    arr[~mask] = np.round(arr[~mask], 4)
    return [None if m else float(v) for v, m in zip(arr.tolist(), mask.tolist())]


def history_to_frame(history: list[dict[str, Any]]) -> pd.DataFrame:
    """Convert the market-service history records into a DataFrame.

    Uses the canonical uppercase column contract (Open/High/Low/Close/Volume)
    expected by app.indicators.
    """
    df = pd.DataFrame(history)
    if df.empty:
        return df
    df["date"] = pd.to_datetime(df["date"])
    rename = {
        "open": "Open",
        "high": "High",
        "low": "Low",
        "close": "Close",
        "volume": "Volume",
    }
    df = df.rename(columns=rename)
    for col in ("Open", "High", "Low", "Close", "Volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.set_index("date").sort_index()


def compute_indicators(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the indicator bundle for a symbol's history.

    Returns per-date indicator columns for chart overlays plus the latest
    values for each indicator (used by screener/validator cards).
    """
    df = history_to_frame(history)
    if df.empty:
        return {"columns": {}, "latest": {}}

    out: dict[str, list[Any]] = {
        "date": [str(d) for d in df.index],
    }

    def _series(name: str, fn) -> None:
        try:
            s = fn(df)
            if isinstance(s, pd.Series):
                out[name] = _clean_series(s)
            elif isinstance(s, tuple):
                for i, part in enumerate(s):
                    if isinstance(part, pd.Series):
                        out[f"{name}_{i}"] = _clean_series(part)
        except Exception:  # noqa: BLE001 - one indicator failing must not kill the bundle
            out[name] = [None] * len(df)

    _series("sma20", lambda d: sma(d["Close"], 20))
    _series("sma50", lambda d: sma(d["Close"], 50))
    _series("sma200", lambda d: sma(d["Close"], 200))
    _series("ema9", lambda d: ema(d["Close"], 9))
    _series("ema21", lambda d: ema(d["Close"], 21))
    _series("rsi", lambda d: rsi(d["Close"], 14))
    _series("atr", lambda d: atr(d, 14))
    _series("macd", lambda d: macd(d["Close"]))
    _series("stoch", lambda d: stochastic_oscillator(d, k_period=10))
    _series("obv", lambda d: obv(d))
    _series("vwap", lambda d: vwap(d))
    _series("vol_ma20", lambda d: sma(d["Volume"], 20))
    _series("cmf", lambda d: cmf(d, period=20))
    _series("mfi", lambda d: mfi(d, period=14))
    _series("psar", lambda d: psar(d))
    _series("ad_line", lambda d: ad_line(d))

    latest: dict[str, Any] = {}
    for name in (
        "sma20",
        "sma50",
        "sma200",
        "ema9",
        "ema21",
        "rsi",
        "atr",
        "macd_0",
        "macd_1",
        "macd_2",
        "stoch_0",
        "stoch_1",
        "obv",
        "vwap",
        "vol_ma20",
        "cmf",
        "mfi",
        "psar",
        "ad_line",
    ):
        col = out.get(name)
        if col is None:
            continue
        latest[name] = next((v for v in reversed(col) if v is not None), None)

    # Trend context helpers — guard against NaN reaching JSON (invalid JSON
    # token: browsers' res.json() would throw).
    closes = df["Close"].tolist()
    if len(closes) >= 2 and closes[-2]:
        raw = ((closes[-1] - closes[-2]) / closes[-2]) * 100
        latest["change_pct"] = round(raw, 2) if not math.isnan(raw) else None
    else:
        latest["change_pct"] = None

    return {"columns": out, "latest": latest}


def momentum_signal(latest: dict[str, Any]) -> dict[str, Any]:
    """Derive a compact BUY/HOLD/SELL read from the latest indicator bundle."""
    rsi_raw = latest.get("rsi")
    macd_line_raw = latest.get("macd_0")
    macd_sig_raw = latest.get("macd_1")
    if rsi_raw is None or macd_line_raw is None or macd_sig_raw is None:
        return {"signal": "UNKNOWN", "score": 0, "reasons": []}
    try:
        rsi_val = float(rsi_raw)
        macd_line = float(macd_line_raw)
        macd_signal = float(macd_sig_raw)
    except (TypeError, ValueError):
        return {"signal": "UNKNOWN", "score": 0, "reasons": []}

    reasons: list[str] = []
    score = 0

    if rsi_val < 30:
        score += 2
        reasons.append("RSI oversold (<30)")
    elif rsi_val < 45:
        score += 1
        reasons.append("RSI weak")
    elif rsi_val > 70:
        score -= 2
        reasons.append("RSI overbought (>70)")
    elif rsi_val > 55:
        score -= 1
        reasons.append("RSI strong")

    if macd_line > macd_signal and macd_line > 0:
        score += 1
        reasons.append("MACD bullish cross")
    elif macd_line < macd_signal and macd_line < 0:
        score -= 1
        reasons.append("MACD bearish cross")

    if score >= 2:
        signal = "BUY"
    elif score <= -2:
        signal = "SELL"
    elif score >= 1:
        signal = "ACCUMULATE"
    elif score <= -1:
        signal = "REDUCE"
    else:
        signal = "HOLD"

    return {"signal": signal, "score": score, "reasons": reasons}
