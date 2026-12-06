"""Offline tests for the JSON persistence helpers in backend/app/_fifo.py."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app._fifo import load_json, save_json  # pyright: ignore[reportMissingImports]  # noqa: E402


# ── JSON helpers ─────────────────────────────────────────────────────────


def test_load_json_valid_roundtrip(tmp_path: Path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps([{"x": 1}]))
    assert load_json(p) == [{"x": 1}]


def test_load_json_missing_returns_empty(tmp_path: Path):
    assert load_json(tmp_path / "nope.json") == []


def test_load_json_corrupt_returns_empty(tmp_path: Path):
    p = tmp_path / "bad.json"
    p.write_text("{ not json }")
    assert load_json(p) == []


def test_save_json_creates_parents_and_roundtrips(tmp_path: Path):
    p = tmp_path / "deep" / "nested" / "out.json"
    save_json(p, [{"a": 1}, {"b": 2}])
    assert p.exists()
    assert json.loads(p.read_text()) == [{"a": 1}, {"b": 2}]


def test_save_json_handles_unknown_types_via_default_str(tmp_path: Path):
    p = tmp_path / "x.json"
    save_json(p, {"when": Path("/tmp")})
    assert "tmp" in p.read_text()


# ── Forex helper ─────────────────────────────────────────────────────────


# ── FIFOEngine basics ────────────────────────────────────────────────────


def _engine() -> tuple[FIFOEngine, dict]:
    return FIFOEngine(live_forex=16300.0), {}
