"""The one measured long signal for a washed-out tape (docs/25, round 28)."""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from . import method as M
from .bars import Frames
from .model import Geometry, WatchItem
from .screen import MAX_BREAKOUT_PCT, _ensured_features, _geometry, _relative_strength

log = logging.getLogger(__name__)

FAMILY = "washout_donchian"
SIDE = "long"
EXIT = "bna_2_3"
TARGET_ATR = 2.0
STOP_ATR = 3.0
HOLD_BARS = 25
MAX_SIGNALS = 12
NEAR_GAP_PCT = 3.0
BAR_WIN_RATE = 0.80
BAR_AVG_RET_PCT = 5.0


def clear_cache() -> None:
    _evidence.cache_clear()


@lru_cache(maxsize=1)
def _evidence() -> dict[str, Any] | None:
    source = M.RESULTS / "oos_by_family.csv"
    try:
        family = pd.read_csv(source)
    except Exception as exc:
        log.warning("washout: could not read %s: %s", source.name, exc)
        return None
    row = family[family.get("family") == FAMILY]
    if row.empty:
        return None
    r = row.iloc[0]
    out: dict[str, Any] = {
        "family": FAMILY,
        "side": SIDE,
        "trades": int(r["oos_trades"]),
        "win_rate": float(r["oos_win_rate"]),
        "avg_ret_pct": float(r["oos_avg_ret_pct"]),
        "median_ret_pct": float(r["oos_median_ret_pct"]),
        "max_drawdown_pct": float(r["oos_max_dd_pct"]),
        "folds": int(r["oos_folds"]),
        "fold_min_win_rate": (
            None if pd.isna(r["fold_min_win_rate"]) else float(r["fold_min_win_rate"])
        ),
        "folds_above_60": int(r["folds_above_60pct"]),
        "folds_significant": int(r["folds_significant"]),
        "source": "results/oos_by_family.csv",
        "clears_bar": bool(
            float(r["oos_win_rate"]) >= BAR_WIN_RATE
            and float(r["oos_avg_ret_pct"]) > BAR_AVG_RET_PCT
        ),
        "bar": {"win_rate": BAR_WIN_RATE, "avg_ret_pct": BAR_AVG_RET_PCT},
    }
    ledger = M.RESULTS / "trades_oos.csv"
    try:
        trades = pd.read_csv(ledger)
        cell = trades[trades["spec_id"].astype(str).str.contains(f"exit:{EXIT}|", regex=False)]
        cell = cell[cell["family"] == FAMILY]
        if not cell.empty:
            rets = cell["ret_pct"].astype(float)
            folds = sorted({str(v) for v in cell["fold"]})
            out["executed_exit"] = {
                "name": EXIT,
                "trades": int(len(cell)),
                "win_rate": float((rets > 0).mean()),
                "avg_ret_pct": float(rets.mean()),
                "folds": folds,
            }
    except Exception as exc:
        log.debug("washout: no per-exit split (%s)", exc)
    return out


def evidence() -> dict[str, Any] | None:
    return _evidence()


def _change_pct(panel: Any, i: int) -> float | None:
    if i <= 0:
        return None
    prev = float(panel.close[i - 1])
    if not np.isfinite(prev) or prev <= 0:
        return None
    return 100.0 * (float(panel.close[i]) / prev - 1.0)


def signals(
    frames: Frames,
    as_of: pd.Timestamp,
    breadth: float,
) -> list[dict[str, Any]]:
    """Names that fire the washout breakout on one session.

    Entry: close above the prior 40-session high while breadth is below 0.25.
    The app adds only its execution guard: a breakout more than 15% above the
    high is a gap/corporate action and is not filled. Exit: 2x ATR target,
    3x ATR stop, 25-session cap (the family's dominant measured cell).
    """
    if breadth >= M.BREADTH_CAPITULATION:
        return []
    feat = _ensured_features(frames)
    if feat is None:
        return []
    rs = _relative_strength(frames.bars, as_of, feat)
    out: list[dict[str, Any]] = []
    for code, panel in feat.by_code.items():
        i = panel.index(as_of)
        if i is None or i < max(M.DONCHIAN_N, 15) + 1:
            continue
        if not bool(panel.tradable[i]):
            continue
        close = float(panel.close[i])
        high40 = float(panel.high40[i])
        if not (np.isfinite(close) and close > 0 and np.isfinite(high40) and high40 > 0):
            continue
        breakout_pct = 100.0 * (close / high40 - 1.0)
        if not (0.0 < breakout_pct <= MAX_BREAKOUT_PCT):
            continue
        atr_pct = float(panel.cap_atr_pct[i])
        if not (np.isfinite(atr_pct) and atr_pct > 0.0):
            continue
        turnover = float(panel.turnover60[i])
        turnover_idr = turnover if np.isfinite(turnover) and turnover > 0 else None
        target_pct = TARGET_ATR * atr_pct
        stop_pct = STOP_ATR * atr_pct
        geometry: Geometry = _geometry(
            close,
            M.DEFAULT_EXIT,
            turnover_idr=turnover_idr,
            target_pct=target_pct,
            stop_pct=stop_pct,
            hold=HOLD_BARS,
        )
        rating = rs.get(code)
        change = _change_pct(panel, i)
        out.append(
            {
                "ticker": code,
                "close": round(close, 2),
                "change_pct": None if change is None else round(change, 2),
                "breakout_pct": round(breakout_pct, 2),
                "rs_rating": (
                    round(float(rating), 1)
                    if rating is not None and np.isfinite(rating)
                    else None
                ),
                "atr_pct": round(atr_pct, 2),
                "target_pct": round(target_pct, 2),
                "stop_pct": round(stop_pct, 2),
                "hold_bars": HOLD_BARS,
                "geometry": geometry.as_dict(),
                "note": (
                    "Target lebih dekat daripada stop dengan sengaja: win rate "
                    "terukur tinggi, payoff per kemenangan lebih kecil."
                ),
            }
        )
    out.sort(
        key=lambda s: (-float(s["breakout_pct"]), -float(s.get("rs_rating") or 0.0))
    )
    return out[:MAX_SIGNALS]


def case(
    frames: Frames,
    as_of: pd.Timestamp,
    breadth: float,
    watchlist: tuple[WatchItem, ...] = (),
    withheld: bool = False,
) -> dict[str, Any] | None:
    """The washout panel's whole payload, or None outside the band."""
    if breadth >= M.BREADTH_CAPITULATION:
        return None
    rows = signals(frames, as_of, breadth)
    hits = {str(row["ticker"]) for row in rows}
    near = [
        item.as_dict()
        for item in watchlist
        if item.blocked_by == "breakout"
        and item.ticker not in hits
        and item.distance_pct is not None
        and abs(item.distance_pct) <= NEAR_GAP_PCT
    ]
    state = "withheld" if withheld else ("signal" if rows else "armed")
    return {
        "state": state,
        "withheld": withheld,
        "band": "capitulation",
        "breadth": round(breadth, 4),
        "threshold": M.BREADTH_CAPITULATION,
        "as_of": as_of.date().isoformat(),
        "rule": {
            "family": FAMILY,
            "side": SIDE,
            "entry": (
                f"Close above the prior {M.DONCHIAN_N}-session high while breadth is "
                f"below {M.BREADTH_CAPITULATION:.0%}; gaps above {MAX_BREAKOUT_PCT:.0f}% "
                "are skipped."
            ),
            "exit": (
                f"Target {TARGET_ATR:g}x ATR(14), stop {STOP_ATR:g}x ATR(14), "
                f"{HOLD_BARS}-session cap (bna_2_3)."
            ),
            "cost_pct": round(M.ROUND_TRIP_COST * 100.0, 2),
            "source": "docs/25-bearish-and-sideways-regimes.md; round 28",
        },
        "signals": rows,
        "near_misses": near,
        "evidence": _evidence(),
        "note": (
            "Sinyal alternatif, terpisah dari metode utama. Studi menyebutnya lead, "
            "bukan hasil yang lolos bar 80%/+5%: 71,65% menang dan +3,02% per transaksi "
            "pada 261 transaksi, 3 dari 6 fold. 232 dari 261 transaksi memakai exit ATR "
            "2/3 dan semuanya di satu fold, jadi hasilnya terkonsentrasi. Tidak ada "
            "jaminan; ini angka terukur, bukan ramalan."
        ),
    }
