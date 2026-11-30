"""
Throttled OHLCV data ingestion engine using yfinance.

Downloads daily OHLCV data for IHSG tickers with:
- Per-request delay to avoid overwhelming Yahoo Finance
- Batch pausing every N tickers
- Exponential backoff on rate-limit (HTTP 429) errors
- Graceful handling of delisted/invalid tickers
- Resume support (skip already-downloaded tickers)
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from dataclasses import dataclass, field

import pandas as pd
import yfinance as yf

from config.settings import (
    DEFAULT_INTERVAL,
    DEFAULT_PERIOD,
    INTER_REQUEST_DELAY,
    MAX_RETRIES,
    RETRY_BASE_WAIT,
)
from core.data_cleaner import DataCleaner
from core.database import ParquetStore

logger = logging.getLogger(__name__)

# Shared start-spacing so parallel workers never exceed the old serial
# upstream rate (one request per INTER_REQUEST_DELAY); transfers overlap.
_ingest_lock = threading.Lock()
_last_start_ts = 0.0


def _ingest_throttle() -> None:
    """Space out download starts across workers (same pattern as app.market)."""
    global _last_start_ts
    with _ingest_lock:
        now = time.time()
        wait = INTER_REQUEST_DELAY - (now - _last_start_ts)
        # Reserve the next slot before sleeping so parallel workers queue
        # behind each other instead of waking together.
        _last_start_ts = now + wait if wait > 0 else now
    if wait > 0:
        time.sleep(wait)


@dataclass
class IngestionResult:
    """Summary of a batch ingestion run."""

    success: int = 0
    failed: int = 0
    skipped: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)

    def __str__(self) -> str:
        return (
            f"Ingestion complete: "
            f"{self.success} succeeded, "
            f"{self.failed} failed, "
            f"{self.skipped} skipped. "
            f"Total errors: {len(self.errors)}"
        )


class DataIngestor:
    """
    Production-grade OHLCV downloader for IHSG tickers.

    Orchestrates downloading, cleaning, and storing data while
    respecting Yahoo Finance's undocumented rate limits.

    Usage:
        store = ParquetStore()
        cleaner = DataCleaner()
        ingestor = DataIngestor(store, cleaner)

        # Download everything
        result = ingestor.download_all(tickers, period="5y")
        print(result)

        # Download one ticker
        ok = ingestor.download_ticker("BBCA", period="5y")
    """

    def __init__(
        self,
        store: ParquetStore,
        cleaner: DataCleaner,
    ) -> None:
        self._store = store
        self._cleaner = cleaner

    # ── Single Ticker Download ────────────────────────────────────────────

    def download_ticker(
        self,
        ticker: str,
        period: str = DEFAULT_PERIOD,
        interval: str = DEFAULT_INTERVAL,
    ) -> bool:
        """
        Download, clean, and store OHLCV data for a single ticker.

        Parameters
        ----------
        ticker : str
            IDX ticker code (e.g. 'BBCA'). The '.JK' suffix is
            appended automatically if not present.
        period : str
            yfinance period string (e.g. '5y', '1y', '6mo').
        interval : str
            Data interval (default '1d').

        Returns
        -------
        bool
            True if data was successfully downloaded and stored.
        """
        yf_ticker = self._ensure_jk_suffix(ticker)
        clean_code = ticker.replace(".JK", "").upper()

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                raw_df = yf.download(
                    yf_ticker,
                    period=period,
                    interval=interval,
                    progress=False,
                    auto_adjust=True,
                    timeout=30,
                )

                # Handle MultiIndex columns (yfinance returns this
                # when downloading a single ticker in some versions)
                if isinstance(raw_df.columns, pd.MultiIndex):
                    raw_df.columns = raw_df.columns.get_level_values(0)

                if raw_df.empty:
                    logger.warning(
                        "[%s] No data returned (possibly delisted or invalid).",
                        yf_ticker,
                    )
                    return False

                # Clean the data
                clean_df = self._cleaner.clean(raw_df, ticker=clean_code)

                if clean_df.empty:
                    logger.warning(
                        "[%s] All data removed during cleaning.", yf_ticker
                    )
                    return False

                # Store
                self._store.save(clean_code, clean_df)
                logger.info(
                    "[%s] OK — %d bars stored.", yf_ticker, len(clean_df)
                )
                return True

            except Exception as e:
                error_str = str(e).lower()

                # Detect rate limiting
                if "429" in error_str or "too many requests" in error_str:
                    wait = RETRY_BASE_WAIT * (2 ** (attempt - 1))
                    logger.warning(
                        "[%s] Rate limited (attempt %d/%d). "
                        "Backing off %.0fs...",
                        yf_ticker, attempt, MAX_RETRIES, wait,
                    )
                    time.sleep(wait)
                    continue

                # Non-rate-limit error: log and fail
                logger.error(
                    "[%s] Download failed (attempt %d/%d): %s",
                    yf_ticker, attempt, MAX_RETRIES, e,
                )
                if attempt < MAX_RETRIES:
                    time.sleep(INTER_REQUEST_DELAY * attempt)
                    continue
                return False

        logger.error("[%s] All %d retry attempts exhausted.", yf_ticker, MAX_RETRIES)
        return False

    # ── Batch Download ────────────────────────────────────────────────────

    def download_all(
        self,
        tickers: list[str],
        period: str = DEFAULT_PERIOD,
        interval: str = DEFAULT_INTERVAL,
        resume: bool = True,
        max_workers: int = 4,
    ) -> IngestionResult:
        """Download OHLCV data for all tickers with rate-limiting.

        Parameters
        ----------
        tickers : list[str]
            List of IDX ticker codes.
        period : str
            yfinance period string.
        interval : str
            Data interval.
        resume : bool
            If True, skip tickers that already have data in the store.
        max_workers : int
            Parallel download workers (transfers overlap; starts stay spaced
            by INTER_REQUEST_DELAY via the shared throttle, so the upstream
            rate never exceeds the old serial one).

        Returns
        -------
        IngestionResult
            Summary with counts and error details.
        """
        result = IngestionResult()
        total = len(tickers)

        logger.info(
            "Starting batch ingestion: %d tickers, period=%s, resume=%s, workers=%d",
            total, period, resume, max_workers,
        )

        start_time = time.time()

        # ── Resume: skip if data already exists (cheap stat, serial) ────
        pending: list[str] = []
        for i, ticker in enumerate(tickers, start=1):
            clean_code = ticker.replace(".JK", "").upper()
            if resume and self._store.exists(clean_code):
                last_date = self._store.get_last_date(clean_code)
                logger.debug(
                    "[%d/%d] %s — skipped (data exists, last: %s)",
                    i, total, clean_code,
                    last_date.strftime("%Y-%m-%d") if last_date else "?",
                )
                result.skipped += 1
                continue
            pending.append(clean_code)

        # ── Parallel download (order-preserving; download_ticker never raises)
        workers = max(1, min(max_workers, len(pending))) if pending else 1

        def _one(clean_code: str) -> tuple[str, bool]:
            _ingest_throttle()
            return clean_code, self.download_ticker(clean_code, period=period, interval=interval)

        if pending:
            logger.info("Downloading %d tickers with %d workers...", len(pending), workers)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for clean_code, success in pool.map(_one, pending):
                    if success:
                        result.success += 1
                    else:
                        result.failed += 1
                        result.errors.append({
                            "ticker": clean_code,
                            "reason": "Download failed or returned empty data",
                        })

        elapsed = time.time() - start_time
        logger.info(
            "Batch ingestion finished in %.1f minutes. %s",
            elapsed / 60, result,
        )

        return result

    # ── Helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _ensure_jk_suffix(ticker: str) -> str:
        """Append '.JK' suffix if not already present."""
        t = ticker.strip().upper()
        if not t.endswith(".JK"):
            t = f"{t}.JK"
        return t
