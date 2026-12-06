"""FastAPI application: the IDX scanner, plan and deep dive.

The service is the three tabs' backend: market data, the plan/scanner
pipeline, the invest case, Flow, and the measured backtest. The six-repo
consolidation's unused surfaces are gone; the routes that remain are the ones
the frontend calls.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import CORS_ORIGINS
from app.routers import (  # pyright: ignore[reportAttributeAccessIssue]
    alerts,
    analysis,
    backtest,
    case,
    flow,
    ideas,
    market,
    paper,
    plan,
    scanner,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


# ── Warm BBCA + popular tickers on startup so first user BBCA load is instant ──
# Without this, a cold cache (fresh deploy) makes BBCA.JK yfinance fetch block
# for 2-4s (throttle + network) and UI shows “fetching…” for seconds.
# We pre-warm the most common tickers in a daemon thread so by the time the
# frontend mounts, cache is already fresh or at worst a stale-serve is ready.
def _warm_bbca_cache() -> None:
    import threading

    def _run() -> None:
        try:
            # import inside thread to avoid circular import at module load
            from app.market import fetch_history, fetch_indices, fetch_quote

            popular = ["BBCA", "BBRI", "BMRI", "BBNI", "TLKM", "ASII", "ADRO", "ANTM"]
            # warm quotes (fast, will fill quote:* keys)
            for t in popular:
                try:
                    fetch_quote(t)
                except Exception as e:  # noqa: BLE001
                    logging.getLogger(__name__).warning("warm %s failed: %s", t, e)
            # BBCA histories — the one user reports as slow (1y is default on /markets)
            for period in ("3mo", "6mo", "1y", "2y"):
                try:
                    fetch_history("BBCA", period=period)
                except Exception as e:  # noqa: BLE001
                    logging.getLogger(__name__).warning("warm BBCA %s failed: %s", period, e)
            try:
                fetch_indices()
            except Exception as e:  # noqa: BLE001
                logging.getLogger(__name__).warning("warm indices failed: %s", e)
            logging.getLogger(__name__).info("BBCA warm complete")
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("BBCA warm failed: %s", e)

    threading.Thread(target=_run, daemon=True).start()


def _warm_plan() -> None:
    """Serve the first page from the persisted artifacts, not a cold screen.

    A cache miss is a full universe pass (~1s with the frame cache warm, much
    longer on a first clone). Doing it in a daemon thread means the first
    reader does not pay it; the persisted payload is already the answer when it
    exists, so this is usually a SQLite read.
    """
    import threading

    def _run() -> None:
        try:
            from app.plan import warm

            warm()
            logging.getLogger(__name__).info("plan/scanner warm complete")
        except Exception as exc:  # noqa: BLE001 - a bad warm must not stop the app
            logging.getLogger(__name__).warning("plan warm failed: %s", exc)

    threading.Thread(target=_run, daemon=True, name="warm-plan").start()


app = FastAPI(
    title="Trading Suite API",
    description="IDX scanner, measured plan, deep dive and backtest.",
    version="0.1.0",
    on_startup=[_warm_bbca_cache, _warm_plan],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for router in (
    plan.router,
    case.router,
    flow.router,
    ideas.router,
    analysis.router,
    alerts.router,
    market.router,
    paper.router,
    backtest.router,
    scanner.router,
):
    app.include_router(router)


@app.get("/")
async def root() -> dict:
    return {"app": "trading-suite", "status": "ok"}


@app.get("/api/health")
async def health() -> dict:
    return {
        "status": "ok",
        "services": [
            "scanner",
            "plan",
            "case",
            "flow",
            "ideas",
            "market",
            "analysis",
            "backtest",
            "paper",
            "alerts",
        ],
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
