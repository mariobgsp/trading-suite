"""Offline smoke tests for the trading-suite backend services.

No network: all tests use synthetic history data so they pass on a
fresh checkout without yfinance/Stockbit access.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _synthetic_history(n: int = 120, start: float = 100.0) -> list[dict]:
    """OHLCV series with realistic pullbacks (so indicators stay defined)."""
    from datetime import date, timedelta

    rows = []
    d = date(2026, 1, 1)
    price = start
    for i in range(n):
        # gentle uptrend with occasional pullback days
        drift = 0.004 if i % 7 != 5 else -0.006
        o = price
        c = price * (1 + drift)
        hi = max(o, c) * 1.01
        lo = min(o, c) * 0.99
        rows.append(
            {
                "date": (d + timedelta(days=i)).isoformat(),
                "open": round(o, 2),
                "high": round(hi, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": int(1_000_000 + i * 1000),
            }
        )
        price = c
    return rows


def test_backtest_runs_and_returns_expected_shape():
    from app.backtest import run_backtest

    result = run_backtest(_synthetic_history(), strategy="momentum", initial_capital=10_000_000)
    assert "trades" in result
    assert "equity" in result
    assert "stats" in result
    assert len(result["equity"]) > 0
    assert result["stats"]["total_trades"] >= 0


def test_tsmom_runs_and_needs_warmup():
    from app.backtest import TSMOM_LOOKBACK, WARMUP_BARS, run_backtest

    history = _synthetic_history(n=WARMUP_BARS * 2 + 100)
    result = run_backtest(history, strategy="tsmom", initial_capital=10_000_000)
    assert "error" not in result or not result.get("error")
    assert len(result["equity"]) > 0
    # With warmup trimming, simulation covers only the tail of the series.
    trimmed = run_backtest(
        history, strategy="tsmom", initial_capital=10_000_000, start_idx=TSMOM_LOOKBACK + 10
    )
    assert len(trimmed["equity"]) == len(result["equity"]) - (TSMOM_LOOKBACK + 10)
    # Too little data after warmup -> explicit error, not a crash.
    short = run_backtest(
        _synthetic_history(n=120), strategy="tsmom", initial_capital=10_000_000,
        start_idx=100,
    )
    assert short.get("error")


def test_walk_forward_shape():
    from app.backtest import walk_forward

    # Long enough to split; uptrend should be consistent.
    v = walk_forward(_synthetic_history(n=800), "buyhold")
    assert v is not None
    assert set(v) == {"is_return_pct", "oos_return_pct", "consistent"}
    assert isinstance(v["consistent"], bool)
    # Too short to split -> None, no crash.
    assert walk_forward(_synthetic_history(n=200), "buyhold") is None


def test_indicators_bundle_shapes():
    from app.indicators import compute_indicators

    out = compute_indicators(_synthetic_history())
    cols = out["columns"]
    assert "date" in cols
    assert "rsi" in cols
    assert "macd_0" in cols
    assert len(cols["rsi"]) == len(cols["date"])
    assert out["latest"]["rsi"] is not None


def test_beta_correlation_known_shape():
    # Uses market service; monkeypatch-free path would need network — test the
    # internal math directly instead.
    from app.beta import _corr, _log_returns

    a = _log_returns([100, 101, 102, 103, 104])
    b = _log_returns([100, 102, 104, 106, 108])
    c = _corr(a, b)
    assert c is not None
    assert abs(c - 1.0) < 0.05


# ─── Regression tests for fixed bugs ─────────────────────────────────────────


def test_normalize_ticker_never_munges_us_symbols():
    """Regression: AAPL/BTC must not become AAPL.JK/BTC.JK (was H1 blocker)."""
    from app.market import normalize_ticker

    assert normalize_ticker("BBCA") == "BBCA.JK"
    assert normalize_ticker("BBCA.JK") == "BBCA.JK"
    assert normalize_ticker("^JKSE") == "^JKSE"
    assert normalize_ticker("AAPL") == "AAPL"  # US large cap
    assert normalize_ticker("NVDA") == "NVDA"
    assert normalize_ticker("BTC-USD") == "BTC-USD"
    assert normalize_ticker("USDIDR=X") == "USDIDR=X"


# ─── Flow accuracy harness (signal-quality measurement) ────────────────
