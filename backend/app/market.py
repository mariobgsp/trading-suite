"""Market data service: yfinance fetch wrapper with SQLite caching.

Consolidates the five different yfinance fetch wrappers found across the
source repos (trading-simulator/engine.py:111, stock-backtester/main.py:27,
bot-trading-simulator/core/ingestion.py, ihsg-stock-validator/main.py:270,
stock-screener/main.py) into one rate-limited, cached, .JK-normalized service.
"""

from __future__ import annotations

import concurrent.futures
import logging
import math
import random
import threading
import time
from datetime import date
from typing import Any

import pandas as pd
import yfinance as yf

from app import db, market_store
from app.config import (
    FOREX_CACHE_TTL_SECONDS,
    YFINANCE_CACHE_TTL_SECONDS,
    YFINANCE_HISTORY_CACHE_TTL_SECONDS,
)

logger = logging.getLogger(__name__)

# Known upstream failure modes (yfinance rate-limits, network, schema drift).
# YFDataException/YFRateLimitError are yfinance's own exceptions for
# delisted symbols / HTTP 404 / rate-limit — without them a dead ticker
# blocks for ~3s of internal retries and can 500 the route.
try:
    from yfinance.exceptions import YFDataException, YFRateLimitError

    _UPSTREAM_ERROR_TYPES = (
        ConnectionError,
        TimeoutError,
        ValueError,
        KeyError,
        AttributeError,
        IndexError,
        YFDataException,
        YFRateLimitError,
    )
except ImportError:  # pragma: no cover - yfinance always present in venv
    _UPSTREAM_ERROR_TYPES = (
        ConnectionError,
        TimeoutError,
        ValueError,
        KeyError,
        AttributeError,
        IndexError,
    )

# Short negative cache: a dead/invalid ticker costs ~3s of yfinance retries.
# Remember "no data" for this long so repeated lookups return instantly.
NEGATIVE_CACHE_TTL = 300  # 5 min


class UpstreamDataError(Exception):
    """Raised when a known upstream/data failure occurs.

    The fetch wrappers catch this exact class to serve a stale-cache
    fallback; any OTHER exception type propagates as a real bug instead
    of being silently swallowed.
    """


# Global throttle: 1s was too conservative and made BBCA cold load 4s+.
# yfinance tolerates bursts of ~5 req/s from a single IP when using
# fast_info (small payload). 0.22s cuts BBCA 8-ticker watchlist from 2.8s
# to ~0.5s cold, and warm loads are 0s (SWR stale-serve). Keep background
# refresh deduped so we never hammer even at 0.22s.
_MIN_REQUEST_INTERVAL = 0.35  # seconds between upstream calls
_MAX_REQUEST_INTERVAL = 8.0
_BACKOFF_FACTOR = 2.0
_BACKOFF_DECAY = 0.90
_lock = threading.Lock()
_request_interval = _MIN_REQUEST_INTERVAL
_next_request = 0.0
_consecutive_limits = 0
_refreshing: set[str] = set()
_refresh_lock = threading.Lock()


def _throttle() -> None:
    """Reserve one shared upstream slot, with jitter and adaptive spacing.

    The gate is global rather than per-call: a batch pull and its per-ticker
    fallback draw from the same budget, so a degraded fetch cannot turn into a
    burst. Slots are reserved before sleeping, so parallel workers queue.
    """
    global _next_request
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_request)
        _next_request = slot + _request_interval
    wait = slot - time.monotonic()
    if wait > 0:
        time.sleep(wait + random.uniform(0.0, 0.08))


def _is_rate_limit(exc: BaseException) -> bool:
    if exc.__class__.__name__ == "YFRateLimitError":
        return True
    text = str(exc).lower()
    return "429" in text or "too many requests" in text or "rate limit" in text


def _penalize_rate_limit() -> float:
    """Widen every worker's spacing after a 429 and hold them off for a slot."""
    global _request_interval, _next_request, _consecutive_limits
    with _lock:
        _consecutive_limits += 1
        _request_interval = min(
            _MAX_REQUEST_INTERVAL,
            max(_request_interval * _BACKOFF_FACTOR, 1.0),
        )
        _next_request = max(_next_request, time.monotonic() + _request_interval)
        interval = _request_interval
    # Jitter avoids a line of workers waking on the same 429 boundary.
    time.sleep(interval + random.uniform(0.0, min(2.0, interval * 0.3)))
    return interval


def _upstream_ok() -> None:
    """A successful call slowly returns the shared budget to its baseline."""
    global _request_interval, _consecutive_limits
    with _lock:
        _consecutive_limits = 0
        if _request_interval > _MIN_REQUEST_INTERVAL:
            _request_interval = max(
                _MIN_REQUEST_INTERVAL, _request_interval * _BACKOFF_DECAY
            )


def _spawn_refresh(key: str, fn) -> None:
    """Run fn() in a daemon thread once per key — deduplicates concurrent refreshes."""
    with _refresh_lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def _run() -> None:
        try:
            fn()
        finally:
            with _refresh_lock:
                _refreshing.discard(key)

    threading.Thread(target=_run, daemon=True).start()


# Symbols that must NEVER get the .JK suffix (US stocks, crypto, FX).
_NON_IDX_TICKERS = {
    # US large caps commonly watched by Indonesian traders
    "AAPL",
    "MSFT",
    "GOOGL",
    "GOOG",
    "AMZN",
    "NVDA",
    "TSLA",
    "META",
    "NFLX",
    "AMD",
    "INTC",
    "PLTR",
    "COIN",
    "MSTR",
    "SQQQ",
    "TQQQ",
    # crypto / FX
    "BTC",
    "ETH",
    "USD",
    "EUR",
    "SGD",
    "AUD",
}


def normalize_ticker(ticker: str) -> str:
    """Normalize an IDX ticker to Yahoo format.

    - 'BBCA' -> 'BBCA.JK' (IDX 3-4 letter codes)
    - 'BBCA.JK' stays; indices '^JKSE' pass through
    - crypto/FX ('BTC-USD', 'USDIDR=X') and known US symbols ('AAPL')
      pass through untouched — never blindly append .JK
    """
    t = ticker.strip().upper()
    if not t:
        return t
    if t.startswith("^") or "." in t or "=" in t or "-" in t:
        return t
    if t in _NON_IDX_TICKERS:
        return t
    # IDX convention: 3-4 letter codes are Indonesian
    if len(t) <= 4:
        return f"{t}.JK"
    # Longer symbols: ambiguous. If it looks like a known US name, pass
    # through; otherwise treat as IDX (defensive default).
    if len(t) == 5 and t[-1] == "F":
        return t  # e.g. BRK-B style suffix variants
    return f"{t}.JK"


def fetch_quote(ticker: str, force: bool = False) -> dict[str, Any] | None:
    """Fetch a single quote with SWR caching: stale served instantly, refresh in background."""
    normalized = normalize_ticker(ticker)
    cache_key = f"quote:{normalized}"
    if not force:
        # Dead-ticker fast path: previously failed upstream → return instantly
        if db.get_fresh(f"neg:{cache_key}", NEGATIVE_CACHE_TTL) is not None:
            return None
        fresh = db.get_fresh(cache_key, YFINANCE_CACHE_TTL_SECONDS)
        if fresh is not None:
            return fresh
        # Stale exists → serve instantly and refresh in background (no blocking)
        stale = db.get(cache_key)
        if stale is not None:
            _spawn_refresh(cache_key, lambda: _fetch_quote_upstream(normalized, cache_key))
            return stale

    return _fetch_quote_upstream(normalized, cache_key)


def _fetch_quote_upstream(normalized: str, cache_key: str) -> dict[str, Any] | None:
    try:
        _throttle()
        tick = yf.Ticker(normalized)
        try:
            info = tick.fast_info
        except _UPSTREAM_ERROR_TYPES as exc:
            raise UpstreamDataError(str(exc)) from exc
        quote = {
            "symbol": normalized,
            "price": _safe(info, "last_price"),
            "previous_close": _safe(info, "previous_close"),
            "open": _safe(info, "open"),
            "day_high": _safe(info, "day_high"),
            "day_low": _safe(info, "day_low"),
            "volume": _safe(info, "last_volume"),
            "change": None,
            "change_percent": None,
        }
        if quote["price"] is not None and quote["previous_close"]:
            quote["change"] = round(quote["price"] - quote["previous_close"], 4)
            quote["change_percent"] = round((quote["change"] / quote["previous_close"]) * 100, 2)
        db.set(cache_key, quote)
        return quote
    except UpstreamDataError as exc:
        logger.warning("quote fetch failed for %s: %s", normalized, exc)
        # remember failure so repeated lookups of dead symbols are instant
        try:
            db.set(f"neg:{cache_key}", True)
        except Exception as exc:  # noqa: BLE001 - negative-cache write must never break
            logger.debug("neg-cache write failed for %s: %s", normalized, exc)
        return db.get(cache_key)  # stale fallback


def fetch_quotes(tickers: list[str], force: bool = False) -> dict[str, dict[str, Any]]:
    """Fetch multiple quotes in parallel (throttled), deduped — cold start ~0.5s not 2-3s."""
    # Deduplicate to normalized form, preserve first original for fetch_quote call
    dedup: dict[str, str] = {}
    for t in tickers:
        n = normalize_ticker(t)
        if n not in dedup:
            dedup[n] = t

    if not dedup:
        return {}

    # Fast path: all fresh → sequential is fine and avoids thread overhead
    # But for cold/parallel we use a small pool (IO-bound, yfinance)
    out: dict[str, dict[str, Any]] = {}
    # Use up to 8 workers; yfinance threads=False so we control concurrency
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(dedup))) as pool:
        fut_to_norm = {pool.submit(fetch_quote, orig, force): norm for norm, orig in dedup.items()}
        for fut in concurrent.futures.as_completed(fut_to_norm):
            norm = fut_to_norm[fut]
            try:
                q = fut.result()
            except Exception:  # noqa: BLE001
                q = None
            if q:
                out[norm] = q
    return out


def fetch_history(
    ticker: str,
    period: str = "1y",
    interval: str = "1d",
    force: bool = False,
) -> list[dict[str, Any]]:
    """Fetch OHLCV history with SWR: stale served instantly, refresh in background."""
    normalized = normalize_ticker(ticker)
    cache_key = f"hist:{normalized}:{period}:{interval}"
    # The weekly snapshot is the default daily source: no Yahoo call for a
    # ticker the sync has covered. `force` deliberately skips it, which is what
    # the explicit "pull today's bars" refresh needs.
    # Codes: no_store / no_rows fall back to the existing cache and Yahoo;
    # a broken store must not 500 the route.
    if interval == "1d" and not force:
        try:
            stored = market_store.read_history(normalized, period)
        except Exception:  # noqa: BLE001 - a broken store must fall back, not 500
            stored = []
        if stored:
            return stored
    if not force:
        # Dead-ticker fast path (yfinance retries cost ~3s each)
        if db.get_fresh(f"neg:{cache_key}", NEGATIVE_CACHE_TTL) is not None:
            return []
        fresh = db.get_fresh(cache_key, YFINANCE_HISTORY_CACHE_TTL_SECONDS)
        if fresh is not None:
            return fresh
        stale = db.get(cache_key)
        if stale is not None:
            _spawn_refresh(
                cache_key, lambda: _fetch_history_upstream(normalized, period, interval, cache_key)
            )
            return stale

    return _fetch_history_upstream(normalized, period, interval, cache_key)


def _records_from_frame(df: Any) -> list[dict[str, Any]]:
    """Normalize one yfinance frame to the history record shape (oldest first)."""
    df = df.reset_index()
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    # itertuples is ~10x faster than iterrows here (no per-row Series).
    # Volume is optional (^JKSE/forex frames lack it) — probe first, default 0.
    cols = {c: df.columns.get_loc(c) for c in ("Open", "High", "Low", "Close")}
    vol_idx = df.columns.get_loc("Volume") if "Volume" in df.columns else None
    records = []
    append = records.append
    for row in df.itertuples(index=False, name=None):
        vol = _round(row[vol_idx]) or 0 if vol_idx is not None else 0
        append(
            {
                "date": _fmt_date(row[0]),
                "open": _round(row[cols["Open"]]),
                "high": _round(row[cols["High"]]),
                "low": _round(row[cols["Low"]]),
                "close": _round(row[cols["Close"]]),
                "volume": vol,
            }
        )
    return records


def _split_batch_frame(raw: Any, symbols: list[str]) -> dict[str, Any]:
    """Split a multi-ticker yf.download frame into one frame per symbol.

    Single-ticker downloads come back flat; multi-ticker ones nest the
    symbol on one MultiIndex level (field-first or ticker-first by version).
    """
    if raw is None or getattr(raw, "empty", True):
        return {}
    if not isinstance(getattr(raw, "columns", None), pd.MultiIndex):
        # Single-symbol chunk: flat frame belongs to that symbol. A degraded
        # multi-symbol download can also come back flat — attributing it to
        # symbols[0] would misattribute data, so let the per-ticker fallback
        # fill each symbol instead.
        return {symbols[0]: raw} if len(symbols) == 1 and symbols else {}
    cols = raw.columns
    lvl0 = [str(c) for c in cols.get_level_values(0)]
    lvl1 = [str(c) for c in cols.get_level_values(1)]
    out: dict[str, Any] = {}
    for sym in symbols:
        if sym in lvl1:
            out[sym] = raw.xs(sym, axis=1, level=1)
        elif sym in lvl0:
            out[sym] = raw.xs(sym, axis=1, level=0)
    return out


def _fetch_histories_fallback(
    symbols: list[str],
    period: str,
    interval: str,
    out: dict[str, list[dict[str, Any]]],
    max_workers: int,
) -> None:
    """Per-ticker fill for batch misses — one bad symbol never zeroes the rest."""
    todo = [s for s in symbols if s not in out]
    if not todo:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(todo))) as pool:
        futs = {
            pool.submit(
                _fetch_history_upstream, s, period, interval, f"hist:{s}:{period}:{interval}"
            ): s
            for s in todo
        }
        for fut in concurrent.futures.as_completed(futs):
            try:
                recs = fut.result()
            except Exception:  # noqa: BLE001 - single-ticker failure stays local
                recs = []
            if recs:
                out[futs[fut]] = recs


def _fill_from_cache(
    chunk: list[str],
    period: str,
    interval: str,
    out: dict[str, list[dict[str, Any]]],
) -> None:
    """Keep the last good records for a chunk when the upstream says no."""
    for sym in chunk:
        if sym in out:
            continue
        cached = db.get(f"hist:{sym}:{period}:{interval}")
        if cached:
            out[sym] = cached


def _fetch_history_chunk(
    chunk: list[str],
    period: str,
    interval: str,
    out: dict[str, list[dict[str, Any]]],
    max_workers: int,
) -> None:
    """One throttled `yf.download` for ~100 symbols, with a shared backoff.

    A batch 429 must not fan out into 100 per-ticker calls: that is the exact
    burst that turns a throttle into a block. Rate-limited attempts widen the
    global gate and retry the same batch; only a non-rate failure or a partial
    response falls back to per-ticker fill.
    """
    raw = None
    error: BaseException | None = None
    rate_limited = False
    attempts = 3
    for attempt in range(attempts):
        _throttle()
        try:
            candidate = yf.download(
                " ".join(chunk),
                period=period,
                interval=interval,
                auto_adjust=True,
                progress=False,
                threads=False,
            )
        except _UPSTREAM_ERROR_TYPES as exc:
            error = exc
            if _is_rate_limit(exc):
                rate_limited = True
                interval_s = _penalize_rate_limit()
                logger.warning(
                    "batch rate limited (%d symbols, attempt %d/%d); backoff %.1fs",
                    len(chunk),
                    attempt + 1,
                    attempts,
                    interval_s,
                )
                continue
            logger.warning(
                "batch history fetch failed for %d symbols (attempt %d/%d): %s",
                len(chunk),
                attempt + 1,
                attempts,
                exc,
            )
            break
        _upstream_ok()
        raw = candidate
        if raw is not None and not raw.empty:
            break
        # An empty frame for a large valid batch is usually an upstream
        # condition, not 100 delisted names. Retry once before falling back.
        if attempt < attempts - 1:
            _penalize_rate_limit()
    if raw is None or raw.empty:
        _fill_from_cache(chunk, period, interval, out)
        if rate_limited:
            # Do not turn one blocked batch into a per-ticker burst.
            return
        if len(chunk) > 1:
            _fetch_histories_fallback(chunk, period, interval, out, max_workers)
        return
    for sym, frame in _split_batch_frame(raw, chunk).items():
        cache_key = f"hist:{sym}:{period}:{interval}"
        try:
            records = _records_from_frame(frame)
        except Exception as exc:  # noqa: BLE001 - malformed frame stays local
            logger.debug("batch records failed for %s: %s", sym, exc)
            records = []
        if records:
            db.set(cache_key, records)
            out[sym] = records
            continue
        try:
            db.set(f"neg:{cache_key}", True)
        except Exception as exc:  # noqa: BLE001 - negative-cache write must never break
            logger.debug("neg-cache write failed for %s: %s", sym, exc)
        if sym not in out:
            cached = db.get(cache_key)
            if cached is not None:
                out[sym] = cached
    if len(chunk) > 1:
        # Partial batch (delisted names come back empty): per-ticker fill.
        _fetch_histories_fallback(chunk, period, interval, out, max_workers)


def _refresh_histories_batch(
    symbols: list[str],
    period: str,
    interval: str,
    max_workers: int,
) -> None:
    """Background batch refresh for stale symbols (SWR: served stale already)."""
    discard: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(symbols), 100):
        try:
            _fetch_history_chunk(symbols[i : i + 100], period, interval, discard, max_workers)
        except Exception as exc:  # noqa: BLE001 - background refresh never raises
            logger.debug("batch refresh failed: %s", exc)


def _last_record_date(rows: list[dict[str, Any]] | None) -> date | None:
    if not rows:
        return None
    raw = str(rows[-1].get("date", ""))[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def latest_cached(
    tickers: list[str],
    period: str = "5y",
    interval: str = "1d",
) -> dict[str, list[dict[str, Any]]]:
    """Newest of the weekly store and the app's own history cache, per ticker.

    The live cache is written by the previous refresh; the store is the weekly
    snapshot. Taking the newer of the two is what lets a repeat refresh skip
    names already ahead of the store instead of pulling the whole universe
    again. No network; one store read plus one small read per ticker.
    """
    if interval != "1d":
        return {}
    normalized = sorted({normalize_ticker(t) for t in tickers if t})
    if not normalized:
        return {}
    try:
        store = market_store.read_histories(normalized, period)
    except Exception as exc:  # noqa: BLE001 - a broken store must not break a refresh
        logger.debug("latest_cached: store read failed: %s", exc)
        store = {}
    out: dict[str, list[dict[str, Any]]] = {}
    for sym in normalized:
        cached = db.get(f"hist:{sym}:{period}:{interval}")
        stored = store.get(sym)
        cached_last = _last_record_date(cached)
        stored_last = _last_record_date(stored)
        if cached_last is not None and (stored_last is None or cached_last >= stored_last):
            out[sym] = list(cached or [])
        elif stored is not None:
            out[sym] = list(stored)
    return out


def fetch_histories(
    tickers: list[str],
    period: str = "1y",
    interval: str = "1d",
    force: bool = False,
    max_workers: int = 8,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch OHLCV history for many tickers with ONE yfinance call per chunk.

    Same record shape and SWR semantics as `fetch_history`, but the cache/store
    misses go out as a single `yf.download("A B C")` per ~100 symbols instead
    of one HTTP call per ticker (the N+1 that made universe warms take 900x).
    A failed batch falls back to the per-ticker path for the misses, so one
    bad symbol never zeroes the rest.
    """
    dedup: dict[str, str] = {}
    for t in tickers:
        n = normalize_ticker(t)
        if n and n not in dedup:
            dedup[n] = t
    if not dedup:
        return {}
    symbols = sorted(dedup)

    out: dict[str, list[dict[str, Any]]] = {}
    if interval == "1d" and not force:
        try:
            for sym, rows in market_store.read_histories(symbols, period).items():
                if rows:
                    out[sym] = rows
        except Exception as exc:  # noqa: BLE001 - a broken store must fall back, not 500
            logger.debug("store batch read failed, falling back: %s", exc)
    pending = [s for s in symbols if s not in out]
    if not pending:
        return out
    if not force:
        still_pending: list[str] = []
        stale_syms: list[str] = []
        for sym in pending:
            cache_key = f"hist:{sym}:{period}:{interval}"
            if db.get_fresh(f"neg:{cache_key}", NEGATIVE_CACHE_TTL) is not None:
                continue
            fresh = db.get_fresh(cache_key, YFINANCE_HISTORY_CACHE_TTL_SECONDS)
            if fresh is not None:
                out[sym] = fresh
                continue
            stale = db.get(cache_key)
            if stale is not None:
                out[sym] = stale
                stale_syms.append(sym)
                continue
            still_pending.append(sym)
        if stale_syms:
            # One batch refresh for all stale symbols — not one upstream
            # call per ticker.
            _spawn_refresh(
                f"hist:batch:{period}:{interval}",
                lambda syms=list(stale_syms): _refresh_histories_batch(
                    syms, period, interval, max_workers
                ),
            )
        pending = still_pending
    if not pending:
        return out

    # One upstream call per chunk of ~100 symbols (URL-length bound), one throttle each.
    for i in range(0, len(pending), 100):
        _fetch_history_chunk(pending[i : i + 100], period, interval, out, max_workers)
    return out


def _fetch_history_upstream(
    normalized: str, period: str, interval: str, cache_key: str
) -> list[dict[str, Any]]:
    """One ticker with backoff; a 429 must not become a retry storm."""
    attempts = 3
    rate_limited = False
    for attempt in range(attempts):
        _throttle()
        try:
            raw = yf.download(
                normalized,
                period=period,
                interval=interval,
                auto_adjust=True,
                progress=False,
                threads=False,
            )
        except _UPSTREAM_ERROR_TYPES as exc:
            if _is_rate_limit(exc):
                rate_limited = True
                interval_s = _penalize_rate_limit()
                logger.warning(
                    "history rate limited for %s (attempt %d/%d); backoff %.1fs",
                    normalized,
                    attempt + 1,
                    attempts,
                    interval_s,
                )
                continue
            logger.warning("history fetch failed for %s: %s", normalized, exc)
            break
        _upstream_ok()
        if raw is not None and not raw.empty:
            df = raw
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            records = _records_from_frame(df)
            db.set(cache_key, records)
            return records
        if attempt < attempts - 1:
            _penalize_rate_limit()
    # A rate-limited miss keeps the cached tail; it does not poison the
    # negative cache, because the symbol is fine and the block is temporary.
    if not rate_limited:
        try:
            db.set(f"neg:{cache_key}", True)
        except Exception as exc:  # noqa: BLE001 - negative-cache write must never break
            logger.debug("neg-cache write failed for %s: %s", normalized, exc)
    return db.get(cache_key) or []


def fetch_forex(force: bool = False) -> float | None:
    """USD/IDR rate with SWR — stale served instantly."""
    cache_key = "forex:USDIDR"
    if not force:
        fresh = db.get_fresh(cache_key, FOREX_CACHE_TTL_SECONDS)
        if fresh is not None:
            return fresh
        stale = db.get(cache_key)
        if stale is not None:
            _spawn_refresh(cache_key, lambda: _fetch_forex_upstream(cache_key))
            return stale
    return _fetch_forex_upstream(cache_key)


def _fetch_forex_upstream(cache_key: str) -> float | None:
    try:
        _throttle()
        tick = yf.Ticker("USDIDR=X")
        try:
            rate = _safe(tick.fast_info, "last_price")
        except _UPSTREAM_ERROR_TYPES as exc:
            raise UpstreamDataError(str(exc)) from exc
        if rate:
            db.set(cache_key, rate)
            return rate
    except UpstreamDataError as exc:
        logger.warning("forex fetch failed: %s", exc)
    return db.get(cache_key)


def fetch_indices() -> list[dict[str, Any]]:
    """Fetch configured IHSG index quotes — parallel, SWR-cached."""
    from app.config import IHSG_INDICES

    items = list(IHSG_INDICES.items())  # (name, symbol)

    # fetch in parallel via fetch_quotes helper (already deduped + SWR)
    symbols = [s for _, s in items]
    # fetch_quotes returns dict keyed by normalized, we need to map back to name
    quotes = fetch_quotes(symbols)

    out: list[dict[str, Any]] = []
    for name, symbol in items:
        norm = normalize_ticker(symbol)
        q = quotes.get(norm) or quotes.get(symbol)
        if q:
            # copy to avoid mutating cached object
            qq = dict(q)
            qq["name"] = name
            out.append(qq)
    return out


# ─── helpers ──────────────────────────────────────────────────────────────────


def _safe(obj: Any, attr: str) -> Any:
    if obj is None:
        return None
    try:
        val = getattr(obj, attr, None)
        if val is None:
            return None
        if isinstance(val, pd.Series):
            if len(val) > 0:
                val = val.iloc[-1]
            else:
                return None
        try:
            f = float(val)
            return None if math.isnan(f) else f
        except (TypeError, ValueError):
            return val
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _round(val: Any) -> float | None:
    try:
        if val is None:
            return None
        v = float(val)
        return None if math.isnan(v) else round(v, 4)
    except (TypeError, ValueError):
        return None


def _fmt_date(val: Any) -> str:
    if hasattr(val, "isoformat"):
        return str(val.date())
    return str(val)
