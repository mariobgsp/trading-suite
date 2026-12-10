"""Batch history fetch: frame splitting, optional Volume, fallback, throttle.

Covers `app.market.fetch_histories` and its helpers — the N+1 fix that makes
the universe warm one `yf.download` per ~100 symbols. All upstream calls are
mocked; no network.
"""

from __future__ import annotations

import itertools
import threading
import time

import pandas as pd
import pytest

from app import market


def _frame(symbols: list[str], *, volume: bool = True) -> pd.DataFrame:
    """One ticker (flat) or many (field-first MultiIndex) yfinance frame."""
    idx = pd.DatetimeIndex(["2026-01-02", "2026-01-05"], name="Date")
    data = {f: [100.0 + i for i in range(len(idx))] for f in ("Open", "High", "Low", "Close")}
    if volume:
        data["Volume"] = [1000, 1100]
    if len(symbols) == 1:
        return pd.DataFrame(data, index=idx)
    return pd.concat({sym: pd.DataFrame(data, index=idx) for sym in symbols}, axis=1)


class _StubDB:
    def __init__(self) -> None:
        self.store: dict[str, object] = {}

    def get(self, key, default=None):
        return self.store.get(key, default)

    def get_fresh(self, key, ttl):
        return self.store.get(key)

    def set(self, key, value, ttl=None):
        self.store[key] = value


@pytest.fixture()
def stubbed(monkeypatch):
    stub = _StubDB()
    monkeypatch.setattr(market, "db", stub)
    monkeypatch.setattr(market.market_store, "read_histories", lambda *_a, **_k: {})
    monkeypatch.setattr(market, "_MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(market, "_request_interval", 0.0)
    monkeypatch.setattr(market, "_next_request", 0.0)
    return stub


def test_records_from_frame_without_volume_defaults_zero():
    rows = market._records_from_frame(_frame(["^JKSE"], volume=False))
    assert len(rows) == 2
    assert rows[0]["volume"] == 0
    assert rows[0]["close"] == 100.0


def test_split_field_first_multiindex():
    raw = _frame(["BBCA.JK", "BBRI.JK"])
    split = market._split_batch_frame(raw, ["BBCA.JK", "BBRI.JK"])
    assert set(split) == {"BBCA.JK", "BBRI.JK"}
    assert list(split["BBCA.JK"]["Close"]) == [100.0, 101.0]


def test_split_ticker_first_multiindex():
    raw = _frame(["BBCA.JK", "BBRI.JK"]).swaplevel(axis=1)
    split = market._split_batch_frame(raw, ["BBCA.JK"])
    assert set(split) == {"BBCA.JK"}


def test_split_flat_single_symbol_is_attributed():
    raw = _frame(["BBCA.JK"])
    assert set(market._split_batch_frame(raw, ["BBCA.JK"])) == {"BBCA.JK"}


def test_split_flat_multi_symbol_is_not_misattributed():
    # A degraded multi-symbol download must not blame symbols[0].
    raw = _frame(["BBCA.JK"])
    assert market._split_batch_frame(raw, ["BBCA.JK", "BBRI.JK"]) == {}


def test_latest_cached_prefers_the_newer_of_store_and_cache(stubbed, monkeypatch):
    store_rows = [{"date": "2026-12-08", "close": 100.0}]
    cached_rows = [{"date": "2026-12-10", "close": 101.0}]
    monkeypatch.setattr(
        market.market_store,
        "read_histories",
        lambda *_a, **_k: {"AAA.JK": store_rows},
    )
    stubbed.store["hist:AAA.JK:5y:1d"] = cached_rows
    out = market.latest_cached(["AAA"], "5y")
    assert out["AAA.JK"] == cached_rows


def test_fetch_histories_uses_one_upstream_call(stubbed, monkeypatch):
    calls: list[str] = []

    def fake_download(symbols, **_kw):
        calls.append(symbols)
        return _frame(symbols.split())

    monkeypatch.setattr(market.yf, "download", fake_download)
    out = market.fetch_histories(["BBCA", "BBRI", "TLKM"], period="1y", interval="1d")
    assert calls == ["BBCA.JK BBRI.JK TLKM.JK"]
    assert set(out) == {"BBCA.JK", "BBRI.JK", "TLKM.JK"}
    assert len(out["BBCA.JK"]) == 2


def test_fetch_histories_falls_back_per_ticker_when_batch_fails(stubbed, monkeypatch):
    calls: list[str] = []

    def fake_download(symbols, **_kw):
        calls.append(symbols)
        if " " in symbols:
            raise ConnectionError("batch blew up")
        return _frame([symbols])

    monkeypatch.setattr(market.yf, "download", fake_download)
    out = market.fetch_histories(["BBCA", "BBRI"], period="1y", interval="1d")
    assert len(calls) == 3  # one batch attempt + two per-ticker fills
    assert set(out) == {"BBCA.JK", "BBRI.JK"}


def test_batch_429_is_retried_without_per_ticker_fanout(stubbed, monkeypatch):
    calls: list[str] = []

    class YFRateLimitError(ConnectionError):
        pass

    def fake_download(symbols, **_kw):
        calls.append(symbols)
        raise YFRateLimitError("HTTP 429")

    monkeypatch.setattr(market.yf, "download", fake_download)
    monkeypatch.setattr(market, "_penalize_rate_limit", lambda: 0.0)
    out = market.fetch_histories(["BBCA", "BBRI"], period="1y", interval="1d", force=True)
    # Three batch attempts, no 100-name fan-out of per-ticker requests.
    assert len(calls) == 3, calls
    assert all(" " in call for call in calls)
    assert out == {}


def _spaced_calls(n: int, interval: float) -> list[float]:
    stamps: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        market._throttle()
        with lock:
            stamps.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(stamps)


def test_throttle_reserves_slots_so_workers_do_not_burst(monkeypatch):
    monkeypatch.setattr(market, "_MIN_REQUEST_INTERVAL", 0.05)
    monkeypatch.setattr(market, "_request_interval", 0.05)
    monkeypatch.setattr(market, "_next_request", 0.0)
    stamps = _spaced_calls(3, 0.05)
    gaps = [b - a for a, b in itertools.pairwise(stamps)]
    assert all(g >= 0.02 for g in gaps), gaps
