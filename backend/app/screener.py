"""The canonical IDX ticker universe.

The only thing the app still needs from the old screener: the 900+ code list
that the alert scan and the universe warm iterate. The scanning itself lives
in `app.plan.screen`, where every row carries the plan's own gates.
"""

from __future__ import annotations

from config.tickers import get_yf_tickers

_CACHE: list[str] = []


def get_ticker_universe() -> list[str]:
    """The canonical IDX universe (raw codes, no .JK)."""
    global _CACHE
    if not _CACHE:
        try:
            _CACHE = get_yf_tickers()
        except Exception:  # noqa: BLE001 - a broken list must not stop the app
            _CACHE = [
                "BBCA",
                "BBRI",
                "BMRI",
                "BBNI",
                "TLKM",
                "ASII",
                "ADRO",
                "ANTM",
                "MDKA",
                "MBMA",
                "AMMN",
                "GOTO",
                "INCO",
                "ICBP",
                "UNVR",
                "INDF",
                "KLBF",
                "PGAS",
                "PTBA",
                "SMGR",
            ]
    return _CACHE
