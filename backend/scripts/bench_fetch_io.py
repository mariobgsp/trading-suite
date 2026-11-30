"""Baseline timing harness for backend fetch-IO hot paths.

Companion to scripts/perf_baseline.py (same conventions: temp CACHE_DIR via
env override before app imports, synthetic data, no network, one JSON summary
line). Covers this lane's N+1 wins: store batch reads, one-call yfinance
history batches (mocked upstream with latency), and the ingestion resume scan.

Usage:
    python scripts/bench_fetch_io.py [--tickers 8] [--repeats 3]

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
from unittest import mock

# Route the SQLite cache + market store at temp dirs before app modules import.
_TMP = tempfile.mkdtemp(prefix="bench_fetch_io_")
os.environ["CACHE_DIR"] = _TMP
os.environ["MARKET_DB"] = os.path.join(_TMP, "market.db")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pandas as pd


def _timed(fn, repeats: int = 3) -> dict:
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


def _seed_store(db_path: str, tickers: list[str], days: int = 250) -> None:
    """Minimal synthetic store via the public study-import path (bench-only)."""
    import csv

    from app import market_store

    root = os.path.join(_TMP, "study")
    raw_dir = os.path.join(root, "data", "raw")
    meta_dir = os.path.join(root, "data", "meta")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(meta_dir, exist_ok=True)
    manifest_tickers = {}
    for t in tickers:
        with open(os.path.join(raw_dir, f"{t}.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "open", "high", "low", "close", "volume"])
            for d in range(days):
                w.writerow(
                    [
                        f"2024-{(d % 12) + 1:02d}-{(d % 28) + 1:02d}",
                        100.0,
                        101.0,
                        99.0,
                        100.5 + (d % 5),
                        1000,
                    ]
                )
        manifest_tickers[t] = {"file": os.path.join("data", "raw", f"{t}.csv")}
    with open(os.path.join(meta_dir, "manifest.json"), "w") as fh:
        json.dump({"tickers": manifest_tickers, "generated_at": "bench"}, fh)
    market_store.import_study(root, db_path=db_path)


def _synthetic_frame(days: int = 60) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=days, freq="B")
    base = pd.Series(range(days), index=idx, dtype=float) + 100.0
    return pd.DataFrame(
        {
            "Open": base,
            "High": base + 1.0,
            "Low": base - 1.0,
            "Close": base + 0.5,
            "Volume": 1000.0,
        }
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", type=int, default=8)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument(
        "--latency",
        type=float,
        default=0.03,
        help="simulated upstream seconds per yf.download call",
    )
    args = ap.parse_args()

    from app import market, market_store

    results: dict[str, dict] = {}
    tickers = [f"BENCH{i:02d}" for i in range(args.tickers)]

    # 1. Store: N per-ticker reads vs one batch read (temp MARKET_DB).
    db_path = os.environ["MARKET_DB"]
    _seed_store(db_path, tickers)
    results["store_serial"] = _timed(
        lambda: [market_store.read_history(t, "1y", db_path=db_path) for t in tickers],
        args.repeats,
    )
    results["store_batch"] = _timed(
        lambda: market_store.read_histories(tickers, "1y", db_path=db_path),
        args.repeats,
    )

    # 2. yfinance: N serial downloads vs one batched download (mocked upstream).
    calls: list[str] = []

    def fake_download(tickers_arg, **kw):
        calls.append(str(tickers_arg))
        time.sleep(args.latency)
        names = str(tickers_arg).split()
        if len(names) == 1:
            return _synthetic_frame()
        parts = {n: _synthetic_frame() for n in names}
        return pd.concat(parts, axis=1)

    with mock.patch.object(market.yf, "download", fake_download):
        calls.clear()
        results["yf_serial"] = _timed(
            lambda: [market.fetch_history(t, period="1y", force=True) for t in tickers],
            1,
        )
        results["yf_serial"]["upstream_calls"] = len(calls)
        calls.clear()
        results["yf_batch"] = _timed(
            lambda: market.fetch_histories(tickers, period="1y", force=True),
            1,
        )
        results["yf_batch"]["upstream_calls"] = len(calls)

    # 3. Ingestion resume scan: per-ticker exists()+full-read cost (temp dir).
    from core.database import ParquetStore

    store_dir = os.path.join(_TMP, "ohlcv")
    store = ParquetStore(data_dir=__import__("pathlib").Path(store_dir))
    for t in tickers:
        frame = _synthetic_frame(250)
        frame.index.name = "Date"
        store.save(t, frame)

    def _resume_scan() -> int:
        n = 0
        for t in tickers:
            if store.exists(t):
                store.get_last_date(t)
                n += 1
        return n

    results["ingest_resume_scan"] = _timed(_resume_scan, args.repeats)

    for name, res in results.items():
        print(
            f"{name:22s} median={res['ms_median']:10.1f}ms "
            f"min={res['ms_min']:.1f} max={res['ms_max']:.1f} {res.get('upstream_calls', '')}"
        )
    s, b = results["yf_serial"]["ms_median"], results["yf_batch"]["ms_median"]
    ss, sb = results["store_serial"]["ms_median"], results["store_batch"]["ms_median"]
    print(f"yfinance batch speedup: {s / b:.1f}x  |  store batch speedup: {ss / sb:.1f}x")
    print(json.dumps({"bench": "fetch_io", "tickers": args.tickers, "results": results}))


if __name__ == "__main__":
    main()
