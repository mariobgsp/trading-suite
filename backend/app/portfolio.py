"""The curated watchlist, and the JSON files the Flow cards read.

The FIFO engine and the journal/pending-order writers belonged to a removed
surface; the watchlist is the one thing the shipping Flow page still asks for.
"""

from __future__ import annotations

from app._fifo import load_json, save_json
from app.config import DATA_DIR

WATCHLIST_PATH = DATA_DIR / "watchlist.json"

# Curated from the NYAHAM vault watchlist.
DEFAULT_WATCHLIST = [
    "BBCA",
    "BMRI",
    "ADRO",
    "ADMR",
    "AMMN",
    "ANTM",
    "ASRM",
    "AVIA",
    "BULL",
    "BUMI",
    "ELSA",
    "GTSI",
    "HUMI",
    "INCO",
    "INET",
    "ISAT",
    "MBMA",
    "MEDC",
    "NRCA",
    "PTRO",
    "TPIA",
    "TLKM",
    "ASII",
    "BBRI",
]


def get_watchlist() -> list[str]:
    """The saved watchlist, creating the file with the curated default once."""
    if not WATCHLIST_PATH.exists():
        save_json(WATCHLIST_PATH, DEFAULT_WATCHLIST)
    return load_json(WATCHLIST_PATH)
