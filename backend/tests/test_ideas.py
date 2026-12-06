"""The Ideas board: what it shows, why it shows it, and the details behind it."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app import ideas
from app.plan import detection
from app.plan.bars import Frames
from app.plan.features import Features


def _frame(end: str = "2026-01-02", start: float = 80.0, stop: float = 110.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=260)
    close = np.linspace(start, stop, len(dates))
    high = close * 1.005
    low = close * 0.995
    open_ = close.copy()
    volume = np.full(len(dates), 1_000_000.0)
    # The final session is a clean breakout: high volume, close on the high.
    close[-1] = stop
    high[-1] = stop * 1.005
    low[-1] = stop * 0.97
    open_[-1] = stop * 0.98
    volume[-1] = 3_000_000.0
    return pd.DataFrame(
        {"date": dates, "open": open_, "high": high, "low": low, "close": close, "volume": volume}
    )


def _frames() -> Frames:
    aaa = _frame(stop=110.0)
    bbb = _frame(stop=100.0)
    bench = _frame(start=100.0, stop=120.0)
    frames = Frames(bars={"AAA": aaa, "BBB": bbb}, benchmark=bench, source="test")
    frames.features = Features.build(frames.bars)
    return frames


def _plan() -> dict:
    return {
        "as_of": "2026-01-02",
        "session_label": "Fri 02 Jan 2026",
        "source": "test",
        "verdict": {"state": "ENTER"},
        "costs": {"buy_fee_pct": 0.15, "sell_fee_pct": 0.25},
        "evidence": {"caveat": "measured, not a forecast"},
        "ranked": [
            {"ticker": "AAA", "conditions_passed": 3, "conditions": {}, "screens": []},
            {"ticker": "BBB", "conditions_passed": 2, "conditions": {}, "screens": []},
        ],
        "idx": {},
        "candidates": [
            {
                "ticker": "AAA",
                "name": "AAA Tbk",
                "as_of": "2026-01-02",
                "close": 110.0,
                "change_pct": 2.0,
                "rs_rating": 96.0,
                "breadth": 0.7,
                "breakout_pct": 1.2,
                "vol20": 1.5,
                "vol20_median": 2.0,
                "turnover_idr": 1_000_000_000.0,
                "gates": [
                    {
                        "key": "breakout",
                        "label": "Breakout",
                        "passed": True,
                        "value": 1.2,
                        "threshold": 0.0,
                        "unit": "%",
                        "text": "closed above the high",
                        "history": {"held_sessions": 1, "first_true_session": "2026-01-02", "series": [True]},
                    }
                ],
                "geometry": {
                    "entry_ref": 110.0,
                    "stop_price": 71.5,
                    "target_price": 124.3,
                    "reward_risk": 0.37,
                    "target_pct": 13.0,
                    "stop_pct": 35.0,
                    "hold_bars": 95,
                    "position_idr": 2_000_000,
                    "max_loss_idr": 700_000,
                    "friction": {"round_trip_pct": 0.5},
                },
                "reason": {
                    "signal_session": "2026-01-02",
                    "entry_session": "2026-01-05",
                    "entry_basis": "next open",
                    "known_from": "at the close",
                    "breakout_date": "2026-01-02",
                    "sessions_since_breakout": 0,
                    "window": 1,
                    "history": [
                        {"session": "2026-01-02", "gates_passed": 6, "gates_total": 6}
                    ],
                    "levels": {"donchian_level": 108.7},
                    "ar": {"down_price": 79.0, "up_price": 141.0, "tick_idr": 1},
                },
            }
        ],
        "watchlist": [
            {
                "ticker": "BBB",
                "name": "BBB Tbk",
                "close": 100.0,
                "blocked_by": "breakout",
                "distance_pct": -1.0,
                "distance_text": "1.0% under its 40-session high.",
                "rs_rating": 91.0,
                "gates_passed": 5,
                "gates_total": 6,
            }
        ],
    }


def test_board_has_a_ready_idea_with_why_and_details(monkeypatch):
    monkeypatch.setattr(detection, "load_report", lambda: {})
    payload = ideas.build(_plan(), _frames(), snapshot={"hasBook": False})
    assert payload["counts"]["ready"] == 1
    assert payload["counts"]["waiting"] == 1
    ready = next(idea for idea in payload["ideas"] if idea["ticker"] == "AAA")
    assert ready["status"] == "ready"
    assert ready["entry"] == 110.0 and ready["stop"] == 71.5 and ready["target"] == 124.3
    assert ready["why"]["summary"].startswith("Cleared every condition")
    assert ready["why"]["gates"][0]["key"] == "breakout"
    assert ready["details"]["geometry"]["hold_bars"] == 95
    assert ready["details"]["levels"]["donchian_level"] == 108.7
    # The five checks are all present, and the breakout bar confirms.
    keys = [check["key"] for check in ready["why"]["quality"]["checks"]]
    assert keys == ["volume", "close_strength", "extension", "relative_strength", "base"]
    assert ready["why"]["quality"]["confirmed"] is True


def test_watch_idea_carries_the_blocker_and_trigger(monkeypatch):
    monkeypatch.setattr(detection, "load_report", lambda: {})
    payload = ideas.build(_plan(), _frames(), snapshot={"hasBook": False})
    waiting = next(idea for idea in payload["ideas"] if idea["ticker"] == "BBB")
    assert waiting["status"] == "waiting"
    assert waiting["why"]["blocked_by"] == "breakout"
    assert waiting["details"]["levels"]["trigger"] is not None
    assert waiting["entry"] == waiting["details"]["levels"]["trigger"]


def test_detection_block_quotes_the_measured_report(monkeypatch):
    report = {
        "selected": "volume_close_not_extended",
        "uplift_win_rate": 0.0497,
        "generated_at": "2026-12-06T00:00:00",
        "bars_session": "2026-01-02",
        "variants": {
            "all": {"signals": 151, "win_rate": 0.7616, "avg_ret_pct": 2.218},
            "volume_close_not_extended": {
                "signals": 53,
                "win_rate": 0.8113,
                "avg_ret_pct": 3.905,
            },
        },
    }
    monkeypatch.setattr(detection, "load_report", lambda: report)
    payload = ideas.build(_plan(), _frames(), snapshot={"hasBook": False})
    assert payload["detection"]["baseline_signals"] == 151
    assert payload["detection"]["confirmed_signals"] == 53
    assert payload["detection"]["uplift_win_rate"] == 0.0497


def test_paper_positions_are_folded_in_and_do_not_duplicate_candidates(monkeypatch):
    monkeypatch.setattr(detection, "load_report", lambda: {})
    snapshot = {
        "hasBook": True,
        "open_positions": [
            {"ticker": "AAA", "entry_date": "2026-01-05", "entry_price": 111.0,
             "last_price": 113.0, "unrealized_pct": 1.8, "stop": 72.0, "target": 125.0}
        ],
        "closed_trades": [],
        "stats": {"closed_count": 0, "open_count": 1},
    }
    payload = ideas.build(_plan(), _frames(), snapshot=snapshot)
    aaa = [idea for idea in payload["ideas"] if idea["ticker"] == "AAA"]
    assert len(aaa) == 1
    assert aaa[0]["status"] == "open"
    assert aaa[0]["pnl_pct"] == 1.8
