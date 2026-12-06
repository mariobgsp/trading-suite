"""API router: the pattern backtests behind the deep-dive page."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Query

from app.backtest import pattern_backtests

router = APIRouter(prefix="/api/analysis", tags=["analysis"])


@router.get("/backtest/{ticker}")
async def pattern_backtest(ticker: str, force: bool = Query(False)) -> dict[str, Any]:
    """Backtest pullback / breakout / mild-mover patterns on this stock."""
    return await asyncio.to_thread(pattern_backtests, ticker.upper(), force)
