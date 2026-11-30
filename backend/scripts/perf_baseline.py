"""Baseline timing harness for backend compute hot paths.

Measures wall time of the vectorized hot loops on synthetic data so future
lanes can prove 10-100x p95 wins on the same box. No network, no cache writes
to the real store (uses a temp dir via CACHE_DIR override).

Usage:
    python scripts/perf_baseline.py [--bars 500] [--tickers 30]

Prints per-op ms plus a one-line JSON summary for the verifier.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time

# Route the SQLite cache at a temp dir before app modules import.
_TMP = tempfile.mkdtemp(prefix="perf_baseline_")
os.environ["CACHE_DIR"] = _TMP

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np


def _synthetic_history(n: int, seed: int = 7) -> list[dict]:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0005, 0.015, n)
    close = 1000.0 * np.cumprod(1 + rets)
    spread = np.abs(rng.normal(0.005, 0.003, n))
    out = []
    for i in range(n):
        c = float(close[i])
        o = float(close[i - 1]) if i else c
        h = max(o, c) * (1 + spread[i])
        lo = min(o, c) * (1 - spread[i])
        out.append(
            {
                "date": f"2024-01-{(i % 28) + 1:02d}",
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": int(1_000_000 + rng.integers(-200_000, 500_000)),
            }
        )
    return out


def _timed(fn, repeats: int = 5) -> dict:
    samples = []
    result = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        result = fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    try:
        n = len(result)  # type: ignore[arg-type]
    except TypeError:
        n = None
    return {
        "ms_median": round(statistics.median(samples), 2),
        "ms_min": round(min(samples), 2),
        "ms_max": round(max(samples), 2),
        "repeats": repeats,
        "n_items": n,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=500)
    ap.add_argument("--tickers", type=int, default=30)
    ap.add_argument("--repeats", type=int, default=5)
    args = ap.parse_args()

    from app import backtest, indicators, market, screener

    hist = _synthetic_history(args.bars)
    frame_hist = hist  # list-of-dicts is the shared service contract

    results: dict[str, dict] = {}
    results["indicators_bundle"] = _timed(
        lambda: indicators.compute_indicators(frame_hist), args.repeats
    )
    results["backtest_momentum"] = _timed(
        lambda: backtest.run_backtest(frame_hist, "momentum"), args.repeats
    )
    results["screener_analyze"] = _timed(
        lambda: screener.analyze_single(frame_hist, "BBCA"), args.repeats
    )

    # History-record conversion path (the old iterrows hotspot), timed on a
    # synthetic yfinance-shaped frame without network.
    import pandas as pd

    df = pd.DataFrame(
        {
            "Open": [h["open"] for h in hist],
            "High": [h["high"] for h in hist],
            "Low": [h["low"] for h in hist],
            "Close": [h["close"] for h in hist],
            "Volume": [h["volume"] for h in hist],
        }
    )
    results["market_record_build"] = _timed(
        lambda: [
            {
                "date": market._fmt_date(d),
                "open": market._round(o),
                "high": market._round(h),
                "low": market._round(lo),
                "close": market._round(c),
                "volume": market._round(v) or 0,
            }
            for d, o, h, lo, c, v in zip(
                df.index, df["Open"], df["High"], df["Low"], df["Close"], df["Volume"]
            )
        ],
        args.repeats,
    )

    # Scan-cache key stability (cheap, proves cache hit path is wired).
    tickers = [f"T{i:04d}" for i in range(args.tickers)]
    k1 = screener._scan_cache_key(tickers, "behavior", False)
    k2 = screener._scan_cache_key(tickers, "behavior", False)
    results["scan_cache_key"] = {"stable": k1 == k2, "key": k1}

    for name, res in results.items():
        print(f"{name:22s} {res}")
    print("BASELINE_JSON " + json.dumps(results))


if __name__ == "__main__":
    main()
