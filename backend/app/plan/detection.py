"""Setup-quality checks, and the measurement that justifies them.

The plan's chain is the study's: breakout, breadth, relative strength, quiet
volatility. It says a name is *eligible*, not that this particular breakout is
a good one. The Ideas surface adds a second, separately measured layer:

    volume confirmation   the breakout came on ≥1.5× the 60-session median
    close strength        the close sat in the top 40% of the day's range
    not extended          no more than 5% above the 40-session high
    stronger RS           top 5% of 120-session momentum, not merely top 10%
    tight base            the 20-session range is ≤25%

Each check is causal at the signal close. `scripts/detection_report.py` replays
the shipped chain on the study's own bars, enters at the next open, applies the
study's own 13/35/95 exit, and reports the win rate of the baseline against each
quality variant. The Ideas page quotes that report rather than inventing a
score.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from app.config import DATA_DIR

from . import method as M
from .bars import Frames

REPORT_PATH = DATA_DIR / "detection.json"

# Thresholds are deliberately round numbers a reader can check by hand. They
# are filters on top of the measured chain, never replacements for its gates.
VOLUME_RATIO_MIN = 1.5
CLOSE_LOCATION_MIN = 0.60
MAX_EXTENSION_PCT = 5.0
RS_MIN = 95.0
MAX_BASE_RANGE_PCT = 25.0
# The set the measured report selected (close strength + not extended + top-5% RS).
# Volume is a displayed check but was not predictive in this sample.
CONFIRMED_KEYS = ("close_strength", "extension", "relative_strength")


@dataclass(frozen=True)
class QualityCheck:
    key: str
    label: str
    passed: bool
    value: float | None
    threshold: float
    text: str

    def as_dict(self) -> dict[str, object]:
        return dict(
            key=self.key,
            label=self.label,
            passed=self.passed,
            value=None if self.value is None else round(self.value, 3),
            threshold=self.threshold,
            text=self.text,
        )


def _check(
    key: str, label: str, value: float, threshold: float, passed: bool, text: str
) -> QualityCheck:
    return QualityCheck(
        key=key,
        label=label,
        passed=bool(passed) if np.isfinite(value) else False,
        value=float(value) if np.isfinite(value) else None,
        threshold=threshold,
        text=text,
    )


def quality_checks(feat: Any, i: int, rs_rating: float) -> tuple[QualityCheck, ...]:
    """The five causal confirmation checks at row `i`."""
    close = float(feat.close[i])
    high40 = float(feat.high40[i])
    volume_ratio = float(feat.volume_ratio[i])
    location = float(feat.close_location[i])
    base_range = float(feat.range20_pct[i])
    extension = 100.0 * (close / high40 - 1.0) if high40 > 0 else float("nan")
    return (
        _check(
            "volume",
            "Volume confirmation",
            volume_ratio,
            VOLUME_RATIO_MIN,
            volume_ratio >= VOLUME_RATIO_MIN,
            f"Breakout volume is {volume_ratio:.1f}× its 60-session median "
            f"(needs {VOLUME_RATIO_MIN:.1f}×).",
        ),
        _check(
            "close_strength",
            "Close strength",
            location,
            CLOSE_LOCATION_MIN,
            location >= CLOSE_LOCATION_MIN,
            f"Closed at {location * 100:.0f}% of the day's range "
            f"(needs {CLOSE_LOCATION_MIN * 100:.0f}% or higher).",
        ),
        _check(
            "extension",
            "Not extended",
            extension,
            MAX_EXTENSION_PCT,
            extension <= MAX_EXTENSION_PCT,
            f"Closed {extension:+.1f}% above the 40-session high "
            f"(max {MAX_EXTENSION_PCT:.0f}%; above that is a gap, not a breakout).",
        ),
        _check(
            "relative_strength",
            "Stronger relative strength",
            rs_rating,
            RS_MIN,
            rs_rating >= RS_MIN,
            f"120-session momentum ranks {rs_rating:.0f} of the universe "
            f"(needs {RS_MIN:.0f}).",
        ),
        _check(
            "base",
            "Tight base",
            base_range,
            MAX_BASE_RANGE_PCT,
            base_range <= MAX_BASE_RANGE_PCT,
            f"The 20-session range is {base_range:.1f}% wide "
            f"(max {MAX_BASE_RANGE_PCT:.0f}%).",
        ),
    )


def quality_score(checks: Iterable[QualityCheck]) -> int:
    return sum(1 for check in checks if check.passed)


def quality_grade(score: int) -> str:
    if score >= 5:
        return "A"
    if score >= 4:
        return "B"
    if score >= 3:
        return "C"
    return "D"


def load_report(path: Path | None = None) -> dict[str, Any]:
    """The last measured detection report, or {} when none has been built."""
    target = path or REPORT_PATH
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _ratio(value: float, base: float) -> float | None:
    return round(value / base, 3) if base else None


def summarize(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """Win rate, target hit rate, average result and profit factor."""
    n = len(outcomes)
    if not n:
        return {"signals": 0, "win_rate": None, "target_rate": None, "avg_ret_pct": None,
                "avg_r": None, "profit_factor": None}
    rets = [float(o["ret_pct"]) for o in outcomes]
    rs = [float(o["r"]) for o in outcomes]
    wins = [v for v in rets if v > 0]
    losses = [v for v in rets if v <= 0]
    gains = sum(wins)
    drag = -sum(losses)
    return {
        "signals": n,
        "win_rate": round(len(wins) / n, 4),
        "target_rate": round(
            sum(1 for o in outcomes if o["outcome"] == "target") / n, 4
        ),
        "avg_ret_pct": round(float(np.mean(rets)), 3),
        "avg_r": round(float(np.mean(rs)), 3),
        "profit_factor": round(gains / drag, 3) if drag > 0 else None,
    }


def _simulate(
    frame: pd.DataFrame, i: int, target_pct: float, stop_pct: float, hold: int
) -> dict[str, Any] | None:
    """Enter at the next open and walk the study's own exit."""
    if i + 1 >= len(frame):
        return None
    opens = frame["open"].to_numpy(float) if "open" in frame else frame["close"].to_numpy(float)
    highs = frame["high"].to_numpy(float)
    lows = frame["low"].to_numpy(float)
    closes = frame["close"].to_numpy(float)
    entry_index = i + 1
    entry = float(opens[entry_index])
    if not np.isfinite(entry) or entry <= 0:
        return None
    target = entry * (1.0 + target_pct / 100.0)
    stop = entry * (1.0 - stop_pct / 100.0)
    end = min(len(frame), entry_index + hold + 1)
    exit_price = float(closes[end - 1])
    outcome = "time"
    exit_index = end - 1
    for j in range(entry_index, end):
        if j > entry_index:
            if float(opens[j]) <= stop:
                exit_price, outcome, exit_index = float(opens[j]), "stop", j
                break
            if float(opens[j]) >= target:
                exit_price, outcome, exit_index = float(opens[j]), "target", j
                break
        # Conservative on an ambiguous bar: the stop is seen before the target.
        if float(lows[j]) <= stop:
            exit_price, outcome, exit_index = stop, "stop", j
            break
        if float(highs[j]) >= target:
            exit_price, outcome, exit_index = target, "target", j
            break
    ret = 100.0 * (exit_price / entry - 1.0) - M.ROUND_TRIP_COST * 100.0
    return {
        "entry_index": entry_index,
        "exit_index": exit_index,
        "entry": round(entry, 2),
        "exit": round(exit_price, 2),
        "ret_pct": round(ret, 3),
        "r": round(ret / stop_pct, 3),
        "outcome": outcome,
    }


def replay(
    frames: Frames,
    spec: M.FamilySpec | None = None,
    exit_method: str = M.DEFAULT_EXIT,
    quality_min: int | None = None,
) -> list[dict[str, Any]]:
    """Every shipped-chain signal on these bars, with its outcome and checks.

    Signals are read at the signal close and entered at the next open, exactly
    as the plan's ticket says. `quality_min` keeps only signals whose check
    score reaches that number; None keeps all of them.
    """
    from . import screen as S

    spec = spec or M.family_spec(M.STUDY_PICK_FAMILY)
    feat = S._ensured_features(frames)
    if feat is None:
        return []
    target_pct, stop_pct, hold = M.exit_for(exit_method)
    benchmark = frames.benchmark
    if benchmark is None or benchmark.empty:
        return []
    bdates = benchmark["date"].to_numpy(dtype="datetime64[ns]")
    bclose = benchmark["close"].to_numpy(float)
    bsma = pd.Series(bclose).rolling(M.BENCH_SMA).mean().to_numpy()

    outcomes: list[dict[str, Any]] = []
    for session_index, stamp in enumerate(bdates):
        session = pd.Timestamp(stamp)
        above_bench = bool(
            np.isfinite(bsma[session_index]) and bclose[session_index] > bsma[session_index]
        )
        if spec.need_bench and not above_bench:
            continue
        breadth, _ = S._breadth(frames.bars, session, feat)
        if breadth < spec.breadth:
            continue
        rs = S._relative_strength(frames.bars, session, feat)
        for code, panel in feat.by_code.items():
            i = panel.index(session)
            if i is None or i < max(M.MA_WINDOW, M.VOL_MEDIAN_WINDOW, M.DONCHIAN_N):
                continue
            if not bool(panel.tradable[i]):
                continue
            close = float(panel.close[i])
            high40 = float(panel.high40[i])
            if not (np.isfinite(close) and close > 0 and np.isfinite(high40) and high40 > 0):
                continue
            breakout = 100.0 * (close / high40 - 1.0)
            if not (0.0 < breakout <= 15.0):
                continue
            vol20 = float(panel.vol20[i])
            vol_threshold = float(panel.vol_q40[i]) if spec.quiet == "q40" else float(panel.vol_med[i])
            if not (np.isfinite(vol20) and vol20 >= 0.05 and np.isfinite(vol_threshold)):
                continue
            if vol20 > vol_threshold:
                continue
            if spec.need_weekly and not (float(panel.w_trend[i]) > 0.5):
                continue
            rating = float(rs.get(code, float("nan")))
            if not (np.isfinite(rating) and rating >= spec.rs_min):
                continue
            checks = quality_checks(panel, i, rating)
            score = quality_score(checks)
            if quality_min is not None and score < quality_min:
                continue
            frame = frames.bars.get(code)
            if frame is None:
                continue
            trade = _simulate(frame, i, target_pct, stop_pct, hold)
            if trade is None:
                continue
            outcomes.append(
                {
                    "ticker": code,
                    "session": session.date().isoformat(),
                    "breakout_pct": round(breakout, 2),
                    "rs_rating": round(rating, 1),
                    "score": score,
                    "checks": {check.key: check.passed for check in checks},
                    **trade,
                }
            )
    return outcomes


def build_report(frames: Frames, path: Path | None = None) -> dict[str, Any]:
    """Replay the chain, compare quality variants, and persist the evidence."""
    base = replay(frames)
    variants: dict[str, dict[str, Any]] = {}
    if base:
        def pick(predicate) -> list[dict[str, Any]]:
            return [o for o in base if predicate(o["checks"], o["score"])]

        variants = {
            "all": summarize(base),
            "volume": summarize(pick(lambda c, s: c["volume"])),
            "volume_close": summarize(pick(lambda c, s: c["volume"] and c["close_strength"])),
            "volume_close_not_extended": summarize(
                pick(lambda c, s: c["volume"] and c["close_strength"] and c["extension"])
            ),
            "close_extension_rs": summarize(
                pick(
                    lambda c, s: c["close_strength"]
                    and c["extension"]
                    and c["relative_strength"]
                )
            ),
            "close_rs": summarize(
                pick(lambda c, s: c["close_strength"] and c["relative_strength"])
            ),
            "extension_rs": summarize(
                pick(lambda c, s: c["extension"] and c["relative_strength"])
            ),
            "score_4": summarize(pick(lambda c, s: s >= 4)),
            "score_5": summarize(pick(lambda c, s: s >= 5)),
        }
    else:
        variants = {"all": summarize([])}

    # Prefer the variant with the best win rate that still has a usable sample;
    # the caller can see every number, so this is a display choice, not a claim
    # that one filter is significant.
    usable = [
        (key, value)
        for key, value in variants.items()
        if key != "all" and value.get("signals", 0) >= 30 and value.get("win_rate") is not None
    ]
    selected = (
        max(
            usable,
            key=lambda item: (
                round(float(item[1]["win_rate"]), 4),
                int(item[1]["signals"]),
                float(item[1]["avg_ret_pct"] or 0),
            ),
        )
        if usable
        else ("all", variants["all"])
    )
    baseline = variants.get("all", summarize([]))
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "family": M.STUDY_PICK_FAMILY,
        "exit_method": M.DEFAULT_EXIT,
        "exit_geometry": {"target_pct": M.exit_for(M.DEFAULT_EXIT)[0],
                          "stop_pct": M.exit_for(M.DEFAULT_EXIT)[1],
                          "hold_bars": M.exit_for(M.DEFAULT_EXIT)[2]},
        "entry": "next open",
        "cost_model": "round-trip 0.50%",
        "bars_session": (
            frames.as_of().date().isoformat() if frames.as_of() is not None else None
        ),
        "first_session": base[0]["session"] if base else None,
        "last_session": base[-1]["session"] if base else None,
        "signals": len(base),
        "variants": variants,
        "selected": selected[0],
        "selected_metrics": selected[1],
        "uplift_win_rate": (
            round(selected[1]["win_rate"] - baseline["win_rate"], 4)
            if selected[1].get("win_rate") is not None and baseline.get("win_rate") is not None
            else None
        ),
    }
    target = path or REPORT_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, indent=2), encoding="utf-8")
    except OSError:
        pass
    return report
