"""Per-frame features, computed once per date instead of once per query.

The screen asks the same causal questions about every name on many sessions:
is it tradable, is it above its 200-day mean, what is its 120-session momentum,
where is its 40-session high, how volatile is it against its own median, when
did the weekly trend turn. Computing them inside `_evaluate` meant a fresh
`rolling(200)`, `resample("W-FRI")` and median for each (name, session) pair,
which is what made a twelve-session replay cost ten seconds.

Every array here is causal: the value at index i uses bars 0..i only, exactly
as the windowed version did. `build` runs the same pandas expressions the old
code ran, so the numbers are identical; `tests/test_plan_features.py` pins that
against the windowed implementations on the real study bars.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import method as M


@dataclass
class FrameFeatures:
    """The columns one name's gate chain reads, aligned to its own dates."""

    dates: np.ndarray
    close: np.ndarray
    above200: np.ndarray
    mom120: np.ndarray
    high40: np.ndarray
    vol20: np.ndarray
    vol_med: np.ndarray
    vol_q40: np.ndarray
    turnover60: np.ndarray
    volume_ratio: np.ndarray
    close_location: np.ndarray
    range20_pct: np.ndarray
    tradable: np.ndarray
    w_trend: np.ndarray
    cap_rsi2: np.ndarray
    cap_ret5: np.ndarray
    cap_ret10: np.ndarray
    cap_dist200: np.ndarray
    cap_atr_pct: np.ndarray

    def index(self, as_of: pd.Timestamp) -> int | None:
        """The row for `as_of`, or None when this name has no bar that session."""
        stamp = np.datetime64(pd.Timestamp(as_of).to_datetime64(), "ns")
        i = int(np.searchsorted(self.dates, stamp, side="right")) - 1
        if i < 0 or self.dates[i] != stamp:
            return None
        return i

    def index_before(self, as_of: pd.Timestamp) -> int | None:
        """The last row at or before `as_of`, for panels that accept a stale name."""
        stamp = np.datetime64(pd.Timestamp(as_of).to_datetime64(), "ns")
        i = int(np.searchsorted(self.dates, stamp, side="right")) - 1
        return i if i >= 0 else None


class Features:
    """The whole universe's features, keyed by code."""

    def __init__(self, by_code: dict[str, FrameFeatures]) -> None:
        self.by_code = by_code

    def __len__(self) -> int:
        return len(self.by_code)

    def get(self, code: str) -> FrameFeatures | None:
        return self.by_code.get(code)

    @classmethod
    def build(cls, bars: dict[str, pd.DataFrame]) -> Features:
        return cls({code: build_frame(frame) for code, frame in bars.items()})


def _fast_weekly_trend(dates: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Weekly close above its 30-week mean, known from the Saturday after.

    Same answer as `screen._weekly_trend`, without building a DataFrame, a
    resample and a merge_asof per call: bucket the daily rows by the Friday
    that ends their week, take the last close in each bucket, run the 30-week
    mean, then map each daily date to the last week that had already ended.
    """
    if len(dates) == 0:
        return np.full(0, np.nan)
    weekday = pd.DatetimeIndex(dates).weekday.to_numpy()
    week_end = dates + ((4 - weekday) % 7).astype("timedelta64[D]")
    _uniq, rev_last = np.unique(week_end[::-1], return_index=True)
    last = len(week_end) - 1 - rev_last
    order = np.argsort(week_end[last])
    weeks = week_end[last][order]
    weekly_close = close[last][order]
    mean = pd.Series(weekly_close).rolling(M.WEEKLY_SMA).mean().to_numpy()
    known = weeks + np.timedelta64(1, "D")
    j = np.searchsorted(known, dates, side="right") - 1
    out = np.full(len(dates), np.nan)
    valid = j >= 0
    out[valid] = (weekly_close > mean)[np.maximum(j[valid], 0)]
    return out


def build_frame(frame: pd.DataFrame) -> FrameFeatures:
    n = len(frame)
    close = frame["close"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float) if "high" in frame else np.full(n, np.nan)
    low = frame["low"].to_numpy(dtype=float) if "low" in frame else np.full(n, np.nan)
    volume = frame["volume"].to_numpy(dtype=float) if "volume" in frame else np.full(n, np.nan)
    dates = frame["date"].to_numpy(dtype="datetime64[ns]")

    s = pd.Series(close, dtype=float)
    sma200 = s.rolling(M.MA_WINDOW).mean().to_numpy()
    above200 = np.isfinite(sma200) & (close > sma200)

    mom120 = np.full(n, np.nan)
    if n > M.RS_LOOKBACK:
        past = close[:-M.RS_LOOKBACK]
        now = close[M.RS_LOOKBACK:]
        ratio = np.full(len(past), np.nan)
        good = past > 0
        ratio[good] = now[good] / past[good] - 1.0
        mom120[M.RS_LOOKBACK:] = ratio

    high40 = pd.Series(high).rolling(M.DONCHIAN_N).max().shift(1).to_numpy()

    vol20 = s.pct_change().rolling(M.VOL_WINDOW).std().to_numpy() * 100.0
    vol_series = pd.Series(vol20)
    vol_med = vol_series.rolling(M.VOL_MEDIAN_WINDOW).median().to_numpy()
    vol_q40 = vol_series.rolling(M.VOL_MEDIAN_WINDOW).quantile(0.40).to_numpy()

    turnover = (s * pd.Series(volume)).rolling(TURNOVER_WINDOW).median().to_numpy()
    volume_median = pd.Series(volume).rolling(TURNOVER_WINDOW).median().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        volume_ratio = np.where(
            np.isfinite(volume_median) & (volume_median > 0), volume / volume_median, np.nan
        )
    span = high - low
    with np.errstate(divide="ignore", invalid="ignore"):
        close_location = np.where(np.isfinite(span) & (span > 0), (close - low) / span, 0.5)
    hi20 = pd.Series(high).rolling(20).max().to_numpy()
    lo20 = pd.Series(low).rolling(20).min().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        range20_pct = np.where(
            np.isfinite(lo20) & (lo20 > 0), 100.0 * (hi20 / lo20 - 1.0), np.nan
        )

    moved = np.abs(np.diff(close, prepend=np.nan)) < 1e-9
    frozen = pd.Series(moved).expanding().mean().to_numpy()

    zero = (volume <= 0) | ~np.isfinite(volume)
    last_nonzero = np.maximum.accumulate(np.where(~zero, np.arange(n), -1))
    zero_run = np.where(last_nonzero >= 0, np.arange(n) - last_nonzero, np.arange(n) + 1)

    rows = np.arange(n)
    tradable = (
        (rows >= M.MA_WINDOW - 1)
        & np.isfinite(close)
        & (close >= MIN_PRICE)
        & (turnover >= MIN_TURNOVER)
        & (zero_run < ZERO_VOLUME_RUN)
        & (frozen < MAX_FROZEN)
    )

    w_trend = _fast_weekly_trend(dates, close)

    rsi2 = _rsi2(s).to_numpy()
    atr = _atr14(
        pd.Series(high, dtype=float), pd.Series(low, dtype=float), s
    ).to_numpy()
    finite = np.isfinite(sma200) & np.isfinite(rsi2) & np.isfinite(atr) & (close > 0)
    dist200 = np.full(n, np.nan)
    dist200[finite] = 100.0 * (close[finite] / sma200[finite] - 1.0)
    atr_pct = np.full(n, np.nan)
    atr_pct[finite] = 100.0 * atr[finite] / close[finite]
    ret5 = _ret(close, 5)
    ret10 = _ret(close, 10)

    return FrameFeatures(
        dates=dates,
        close=close,
        above200=above200,
        mom120=mom120,
        high40=high40,
        vol20=vol20,
        vol_med=vol_med,
        vol_q40=vol_q40,
        turnover60=turnover,
        volume_ratio=volume_ratio,
        close_location=close_location,
        range20_pct=range20_pct,
        tradable=tradable,
        w_trend=w_trend,
        cap_rsi2=rsi2,
        cap_ret5=ret5,
        cap_ret10=ret10,
        cap_dist200=dist200,
        cap_atr_pct=atr_pct,
    )


# The universe filters, shared with the gate chain. They live here because both
# the feature build and the screen read them, and a single definition cannot
# drift from itself.
MIN_PRICE = 50.0
MIN_TURNOVER = 250_000_000.0
MAX_FROZEN = 0.50
TURNOVER_WINDOW = 60
ZERO_VOLUME_RUN = 20


def _ret(close: np.ndarray, periods: int) -> np.ndarray:
    out = np.full(len(close), np.nan)
    if len(close) > periods:
        past = close[:-periods]
        good = past > 0
        out[periods:][good] = 100.0 * (close[periods:][good] / past[good] - 1.0)
    return out


def _rsi2(close: pd.Series) -> pd.Series:
    d = close.diff()
    gains = d.clip(lower=0.0).ewm(alpha=1.0 / 2, adjust=False).mean()
    losses = (-d).clip(lower=0.0).ewm(alpha=1.0 / 2, adjust=False).mean()
    return 100.0 - 100.0 / (1.0 + gains / losses)


def _atr14(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / 14, adjust=False).mean()
