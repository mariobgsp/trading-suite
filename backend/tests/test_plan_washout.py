"""The washout signal: the measured row, the band guard, and the entry rule."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.plan import method as M
from app.plan import washout as W
from app.plan.bars import Frames


def _frame(n: int = 240) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=n)
    close = np.linspace(100.0, 200.0, n)
    return pd.DataFrame(
        {
            "date": dates,
            "open": close * 0.995,
            "high": close * 1.005,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(n, 10_000_000.0),
        }
    )


def test_outside_the_washout_band_there_is_no_case():
    assert W.case(None, pd.Timestamp("2026-12-10"), 0.30) is None


def test_breakout_fires_in_the_washout_band():
    frame = _frame()
    prev = float(frame["close"].iloc[-2])
    frame.loc[frame.index[-1], ["open", "high", "low", "close"]] = [
        prev * 1.01,
        prev * 1.035,
        prev * 1.005,
        prev * 1.03,
    ]
    frames = Frames(bars={"TEST": frame}, benchmark=None)
    rows = W.signals(frames, frame["date"].iloc[-1], 0.20)
    assert rows, "a close above the prior 40-session high did not fire"
    row = rows[0]
    assert row["ticker"] == "TEST"
    assert row["breakout_pct"] > 0
    assert row["geometry"]["entry_ref"] == pytest.approx(row["close"])
    assert row["geometry"]["target_price"] > row["geometry"]["entry_ref"]
    assert row["geometry"]["stop_price"] < row["geometry"]["entry_ref"]


@pytest.mark.skipif(
    not (M.RESULTS / "oos_by_family.csv").exists(),
    reason="study results not found",
)
def test_evidence_is_the_studys_washout_row():
    ev = W.evidence()
    assert ev is not None
    assert ev["family"] == "washout_donchian"
    assert ev["trades"] == 261
    assert ev["win_rate"] == pytest.approx(0.7165, abs=1e-3)
    assert ev["avg_ret_pct"] == pytest.approx(3.019, abs=1e-2)
    assert ev["clears_bar"] is False
    ex = ev.get("executed_exit")
    assert ex is not None
    assert ex["trades"] == 232
    assert ex["folds"] == ["5"]
