"""The parallel fetcher and the detached sync: gate, retries, staleness, parity.

No network anywhere. The study's transport is exercised through a monkeypatched
`_curl_json` returning a canned Yahoo chart body, so the parity test compares
real parse output against the study's own `fetch_one` rather than against a
re-implementation of it.
"""

from __future__ import annotations

import itertools
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_market  # noqa: E402
import sync_market  # noqa: E402

STUDY_ROOT = fetch_market.default_study_root()


# ── fixtures ─────────────────────────────────────────────────────────────────
class _RateLimited(Exception):
    """Stands in for the study's RateLimited."""


class _NoData(Exception):
    """Stands in for the study's NoData."""


class _Clock:
    """A monotonic clock that only moves when someone sleeps."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def _frame(days: list[date], start: float = 1_000.0) -> pd.DataFrame:
    close = [start + i for i in range(len(days))]
    return pd.DataFrame(
        {
            "date": pd.to_datetime(days),
            "open": close,
            "high": [c + 1 for c in close],
            "low": [c - 1 for c in close],
            "close": close,
            "volume": [1_000_000.0] * len(days),
            "adjclose": close,
        }
    )


def _fetcher(tmp_path: Path, fetch, **kwargs) -> fetch_market.Fetcher:
    """A Fetcher with the study's interface but no study and no sleeping."""
    defaults = dict(
        raw_dir=tmp_path / "raw",
        fetch_one=fetch,
        symbols=kwargs.pop("symbols", ["AAA"]),
        benchmark="^JKSE",
        rate_limited=(_RateLimited,),
        no_data=(_NoData,),
        workers=2,
        status_path=None,
        gate=fetch_market.RateGate(0),
    )
    defaults.update(kwargs)
    return fetch_market.Fetcher(**defaults)


# ── the rate gate ────────────────────────────────────────────────────────────
def test_the_gate_spaces_request_slots_across_workers():
    clock = _Clock()
    gate = fetch_market.RateGate(5.0, clock=clock.now, sleep=clock.sleep)
    acquired = []
    for _ in range(3):
        gate.acquire()
        acquired.append(clock.t)

    assert clock.sleeps == pytest.approx([0.2, 0.2], abs=1e-6)
    gaps = [b - a for a, b in itertools.pairwise(acquired)]
    assert all(gap >= 0.19 for gap in gaps), gaps


def test_a_429_widens_the_budget_and_successes_decay_it():
    clock = _Clock()
    gate = fetch_market.RateGate(5.0, clock=clock.now, sleep=clock.sleep)
    baseline = gate.interval
    assert baseline == pytest.approx(0.2)

    gate.rate_limited()
    widened = gate.interval
    assert widened > baseline

    for _ in range(600):
        gate.ok()
    assert gate.interval == pytest.approx(baseline), "successes must walk the interval back"

    for _ in range(40):
        gate.rate_limited()
    assert gate.interval == pytest.approx(gate._cap), "the cool-off must stay bounded"
    assert gate.interval <= 1.6 + 1e-9


# ── retries ──────────────────────────────────────────────────────────────────
def test_a_429_is_requeued_rather_than_dropped(tmp_path: Path):
    days = [date(2026, 12, 1) + timedelta(days=i) for i in range(3)]
    calls: list[str] = []

    def fetch(symbol: str):
        calls.append(symbol)
        if len(calls) <= 2:
            raise _RateLimited("HTTP 429")
        return _frame(days)

    result = _fetcher(tmp_path, fetch).run(force=True)

    assert calls == ["AAA", "AAA", "AAA"], "the symbol must come back, not fall out"
    assert result["fetched"] == 1
    assert result["failures"] == 0
    assert result["state"] == "done"


def test_a_429_gives_up_only_once_the_retries_are_spent(tmp_path: Path):
    def fetch(symbol: str):
        raise _RateLimited("HTTP 429")

    result = _fetcher(tmp_path, fetch, attempts=1).run(force=True)

    assert result["failures"] == 1
    assert result["failed_sample"] == ["AAA"]
    assert result["state"] == "done", "one dead symbol is not a dead run"


def test_the_run_aborts_after_the_rate_limit_budget(tmp_path: Path):
    def fetch(symbol: str):
        raise _RateLimited("HTTP 429")

    fetcher = _fetcher(
        tmp_path,
        fetch,
        symbols=[f"S{i:02d}" for i in range(12)],
        attempts=10,
        max_rate_limits=1,
    )
    result = fetcher.run(force=True, limit=12)

    assert result["state"] == "aborted"
    assert result["ok"] is False
    assert result["fetched"] == 0
    assert result["done"] < result["total"], "an abort must leave work on the table"


def test_a_no_data_symbol_is_a_failure_not_a_crash(tmp_path: Path):
    def fetch(symbol: str):
        raise _NoData("HTTP 404")

    result = _fetcher(tmp_path, fetch).run(force=True)

    assert result["failures"] == 1
    assert result["state"] == "done"


# ── staleness ────────────────────────────────────────────────────────────────
def test_stale_only_skips_a_csv_that_is_already_current(tmp_path: Path):
    target = date(2026, 12, 8)
    days = [target - timedelta(days=2), target]
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    _frame([days[0], target]).to_csv(raw / "BBB.csv", index=False, float_format="%.6g")
    before = (raw / "BBB.csv").read_bytes()

    calls: list[str] = []

    def fetch(symbol: str):
        calls.append(symbol)
        if symbol == "BBB":
            raise AssertionError("a current CSV must not be refetched")
        return _frame(days)

    fetcher = _fetcher(tmp_path, fetch, symbols=["^JKSE", "AAA", "BBB"])
    result = fetcher.run()

    assert "BBB" not in calls
    assert (raw / "BBB.csv").read_bytes() == before
    assert result["skipped"] == 1
    assert result["fetched"] == 2, "the benchmark and the behind name are fetched"
    assert result["target_session"] == target.isoformat()


def test_a_shorter_response_never_deletes_cached_bars(tmp_path: Path):
    """Measured on live data: a truncated ^JKSE window overwrote its 12-08 bar."""
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    cached = _frame([date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)])
    cached.to_csv(raw / "^JKSE.csv", index=False, float_format="%.6g")
    before = (raw / "^JKSE.csv").read_bytes()

    fetcher = _fetcher(
        tmp_path,
        lambda symbol: _frame([date(2026, 12, 4), date(2026, 12, 7)]),
        benchmark="^JKSE",
        symbols=["^JKSE"],
    )
    result = fetcher.run(force=True)

    assert (raw / "^JKSE.csv").read_bytes() == before, "a shorter response deleted bars"
    assert result["stale_responses"] == 1
    assert result["failures"] == 0, "an older window is not a failed fetch"
    assert result["state"] == "done"


def test_a_longer_response_advances_the_csv(tmp_path: Path):
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    _frame([date(2026, 12, 4), date(2026, 12, 7)]).to_csv(
        raw / "AAA.csv", index=False, float_format="%.6g"
    )
    fetcher = _fetcher(
        tmp_path,
        lambda symbol: _frame([date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]),
        symbols=["AAA"],
    )
    result = fetcher.run(force=True)

    assert fetch_market._last_csv_date(raw / "AAA.csv") == date(2026, 12, 8)
    assert result["fetched"] == 1
    assert result["stale_responses"] == 0


def test_force_refetches_even_a_current_csv(tmp_path: Path):
    target = date(2026, 12, 8)
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    _frame([target]).to_csv(raw / "AAA.csv", index=False, float_format="%.6g")
    calls: list[str] = []

    def fetch(symbol: str):
        calls.append(symbol)
        return _frame([target])

    result = _fetcher(tmp_path, fetch, symbols=["AAA"]).run(force=True)

    assert result["fetched"] == 1
    assert result["skipped"] == 0


def test_last_csv_date_reads_the_tail(tmp_path: Path):
    path = tmp_path / "X.csv"
    path.write_text(
        "date,open,high,low,close,volume,adjclose\n"
        "2026-12-01,1,1,1,1,1,1\n"
        "2026-12-08,1,1,1,1,1,1\n",
        encoding="utf-8",
    )
    assert fetch_market._last_csv_date(path) == date(2026, 12, 8)
    assert fetch_market._last_csv_date(tmp_path / "missing.csv") is None


# ── the manifest and the status file ─────────────────────────────────────────
def test_limit_never_shrinks_the_manifest(tmp_path: Path):
    seen: dict[str, list[str]] = {}

    def writer(symbols, failures):  # noqa: ARG001 - the contract matters, not the body
        seen["symbols"] = list(symbols)
        return len(symbols)

    days = [date(2026, 12, 8)]
    fetcher = _fetcher(
        tmp_path,
        lambda symbol: _frame(days),
        symbols=["AAA", "BBB", "CCC"],
        write_manifest=writer,
    )
    result = fetcher.run(force=True, limit=1)

    assert result["total"] == 1
    assert seen["symbols"] == ["AAA", "BBB", "CCC"], "a --limit run is not a universe edit"
    assert result["manifest_symbols"] == 3


def test_the_status_file_records_the_phase_and_the_final_numbers(tmp_path: Path):
    status = tmp_path / "status.json"
    days = [date(2026, 12, 8)]
    fetcher = _fetcher(
        tmp_path, lambda symbol: _frame(days), symbols=["AAA", "BBB"], status_path=status
    )
    fetcher.run(force=True)

    doc = json.loads(status.read_text(encoding="utf-8"))
    assert doc["phase"] == "fetch"
    assert doc["state"] == "done"
    assert doc["done"] == doc["total"] == 2
    assert doc["updated_at"]


# ── background ───────────────────────────────────────────────────────────────
def test_background_respawns_without_the_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    captured: dict[str, object] = {}

    class _Popen:
        def __init__(self, command, **kwargs):
            self.pid = 4242
            captured["command"] = command
            captured["kwargs"] = kwargs

    monkeypatch.setattr(sync_market.subprocess, "Popen", _Popen)
    monkeypatch.setattr(sync_market, "LOGS_DIR", tmp_path)

    out = sync_market._spawn_background(["--background", "--limit", "3"])

    assert out["pid"] == 4242
    assert out["state"] == "background"
    command = captured["command"]
    assert "--background" not in command
    assert command[-2:] == ["--limit", "3"]
    assert str(Path(command[1])) == str(Path(sync_market.__file__).resolve())
    kwargs = captured["kwargs"]
    assert kwargs["start_new_session"] is True
    assert str(kwargs["cwd"]) == str(sync_market.ROOT.parent)


# ── parity with the study's own fetcher ──────────────────────────────────────
CANNED_BODY = json.dumps(
    {
        "chart": {
            "result": [
                {
                    "timestamp": [1762560000, 1762646400],
                    "indicators": {
                        "quote": [
                            {
                                "open": [100.0, 101.0],
                                "high": [102.0, 103.0],
                                "low": [99.0, 100.0],
                                "close": [101.0, 102.0],
                                "volume": [1000.0, 1100.0],
                            }
                        ],
                        "adjclose": [{"adjclose": [50.5, 51.0]}],
                    },
                }
            ],
            "error": None,
        }
    }
)


@pytest.mark.skipif(not (STUDY_ROOT / "src" / "fetch_ohlcv.py").exists(), reason="no study checkout")
def test_written_csv_is_byte_identical_to_the_study_fetcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    study = fetch_market.load_study(STUDY_ROOT)
    monkeypatch.setattr(study, "_curl_json", lambda url, timeout=30: (200, CANNED_BODY))

    expected = study.fetch_one("BBCA")
    assert not expected.empty

    raw = tmp_path / "raw"
    fetcher = fetch_market.Fetcher(
        raw_dir=raw,
        fetch_one=study.fetch_one,
        symbols=["BBCA"],
        benchmark="^JKSE",
        rate_limited=(study.RateLimited,),
        no_data=(study.NoData,),
        status_path=None,
        gate=fetch_market.RateGate(0),
    )
    result = fetcher.run(force=True)

    assert result["fetched"] == 1
    written = (raw / "BBCA.csv").read_text(encoding="utf-8")
    assert written == expected.to_csv(index=False, float_format="%.6g")


def test_a_dropped_connection_is_retried_like_a_429(tmp_path: Path):
    """`HTTP 0` entries in the manifest are transient, not permanent delistings."""
    days = [date(2026, 12, 8)]
    calls: list[str] = []

    def fetch(symbol: str):
        calls.append(symbol)
        if len(calls) == 1:
            raise RuntimeError("DATA: HTTP 0")
        return _frame(days)

    result = _fetcher(tmp_path, fetch).run(force=True)

    assert calls == ["AAA", "AAA"]
    assert result["fetched"] == 1
    assert result["failures"] == 0


def test_a_hard_error_is_recorded_without_a_retry(tmp_path: Path):
    calls: list[str] = []

    def fetch(symbol: str):
        calls.append(symbol)
        raise ValueError("unparsable body")

    result = _fetcher(tmp_path, fetch).run(force=True)

    assert calls == ["AAA"], "a hard error must not burn the retry budget"
    assert result["failures"] == 1
    assert result["state"] == "done"
