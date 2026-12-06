"""HTTP seam for the Ideas page: the plan's names, why, and the details."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app import ideas

router = APIRouter(prefix="/api/ideas", tags=["ideas"])


@router.get("")
async def board(as_of: str | None = Query(None)) -> dict[str, Any]:
    """Every idea for the session: ready, waiting, open and closed."""
    return await asyncio.to_thread(ideas.payload, as_of)


@router.get("/{ticker}")
async def one(ticker: str, as_of: str | None = Query(None)) -> dict[str, Any]:
    """One idea, with the same why/details body the board carries."""
    found = await asyncio.to_thread(ideas.detail, ticker, as_of)
    if found is None:
        raise HTTPException(status_code=404, detail="no idea for that ticker")
    return found
