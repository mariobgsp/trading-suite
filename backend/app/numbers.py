"""Shared numeric builders for API payloads.

The flow cards/series/technicals and the overview movers each grew their own
finite-check/round/clean helpers with identical behavior. They live here now,
once, so a number means the same thing everywhere: non-finite input (NaN, inf,
unparseable) becomes None, never a JSON-invalid token.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd


def finite(value: Any) -> float | None:
    """Return value as a float, or None when it is missing or non-finite."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def round_num(value: float | None, digits: int = 4) -> float | None:
    """Round a clean number, passing None through."""
    return None if value is None else round(value, digits)


def clean_num(value: Any, digits: int = 4) -> float | None:
    """Finite-check then round: the JSON-safe scalar builder."""
    return round_num(finite(value), digits)


def num_list(series: pd.Series | None, digits: int = 4) -> list[float | None]:
    """JSON-safe list form of a series; None stays an empty list."""
    if series is None:
        return []
    return [clean_num(value, digits) for value in series.tolist()]
