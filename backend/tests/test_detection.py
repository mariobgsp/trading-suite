"""The setup-quality checks and the historical outcome walk."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.plan import detection
from app.plan.features import Features


def _frame() -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-01-02", periods=240)
    close = np.full(len(dates), 100.0)
    # A clean breakout bar at the end: 3x volume, close on the high, inside 5%.
    close[-1] = 104.0
    high = close * 1.001
    low = close * 0.995
    high[-1] = 104.2
    low[-1] = 100.0
    open_ = close * 0.999
    volume = np.full(len(dates), 1_000_000.0)
    volume[-1] = 3_000_000.0
    return pd.DataFrame(
        {"date": dates, "open": open_, "high": high, "low": low, "close": close, "volume": volume}
    )


def test_quality_checks_confirm_a_clean_breakout():
    frame = _frame()
    frames = {"AAA": frame}
    features = Features.build(frames)
    panel = features.get("AAA")
    i = len(frame) - 1
    checks = detection.quality_checks(panel, i, 96.0)
    by_key = {check.key: check for check in checks}
    assert by_key["volume"].passed is True
    assert by_key["close_strength"].passed is True
    assert by_key["extension"].passed is True
    assert by_key["relative_strength"].passed is True
    assert by_key["base"].passed is True
    assert detection.quality_score(checks) == 5
    assert detection.quality_grade(5) == "A"


def test_quality_checks_fail_a_weak_close_and_thin_volume():
    frame = _frame()
    frame.loc[frame.index[-1], "close"] = 100.5
    frame.loc[frame.index[-1], "high"] = 104.0
    frame.loc[frame.index[-1], "volume"] = 500_000.0
    panel = Features.build({"AAA": frame}).get("AAA")
    checks = {check.key: check for check in detection.quality_checks(panel, len(frame) - 1, 88.0)}
    assert checks["volume"].passed is False
    assert checks["close_strength"].passed is False
    assert checks["relative_strength"].passed is False


def _sim_frame(path: list[tuple[float, float, float, float, float]]) -> pd.DataFrame:
    rows = []
    for i, (o, h, l, c, v) in enumerate(path):
        rows.append({"date": pd.Timestamp("2026-01-02") + pd.Timedelta(days=i),
                     "open": o, "high": h, "low": l, "close": c, "volume": v})
    return pd.DataFrame(rows)


def test_simulate_target_stop_and_time_exit():
    target = _sim_frame([(100, 101, 99, 100, 1), (100, 114, 99, 113, 1), (113, 114, 112, 113, 1)])
    got = detection._simulate(target, 0, 13.0, 35.0, 95)
    assert got["outcome"] == "target"
    assert got["ret_pct"] > 12.0

    stop = _sim_frame([(100, 101, 99, 100, 1), (100, 101, 64, 65, 1)])
    got = detection._simulate(stop, 0, 13.0, 35.0, 95)
    assert got["outcome"] == "stop"
    assert got["ret_pct"] < -34.0

    flat = _sim_frame([(100, 101, 99, 100, 1), (100, 101, 99, 100, 1), (100, 101, 99, 101, 1)])
    got = detection._simulate(flat, 0, 13.0, 35.0, 95)
    assert got["outcome"] == "time"


def test_summarize_counts_wins_and_profit_factor():
    rows = [
        {"ret_pct": 12.0, "r": 1.0, "outcome": "target"},
        {"ret_pct": -35.0, "r": -1.0, "outcome": "stop"},
        {"ret_pct": 2.0, "r": 0.2, "outcome": "time"},
    ]
    got = detection.summarize(rows)
    assert got["signals"] == 3
    assert got["win_rate"] == round(2 / 3, 4)
    assert got["target_rate"] == round(1 / 3, 4)
    assert got["profit_factor"] == round(14.0 / 35.0, 3)
