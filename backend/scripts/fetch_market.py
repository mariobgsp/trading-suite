"""Parallel, resumable Yahoo chart fetch into the study's CSV cache.

The study's `src/fetch_ohlcv.py` is the transport of record: curl (not urllib,
which Yahoo answers with a blanket 429), the short User-Agent, the query2 ->
query1 host fallback, and the adjclose/close rescale of OHLC. None of that is
re-implemented here. This module imports that file and drives its own
`fetch_one` / `write_manifest` from a thread pool, so the parse math, the CSV
bytes and the manifest's per-file sha256 cannot drift from the research.

What changes is the loop around it:

  * **Concurrency.** The study walks ~941 symbols serially with `--sleep 0.7`,
    so a full refresh cannot finish under ~19 minutes. Here N workers share one
    rate gate: request slots are reserved on a monotonic clock, so workers queue
    for the budget instead of bursting at it.
  * **Adaptive backoff.** A 429 widens the interval for every worker (bounded
    cool-off) and puts the symbol back in the queue; successes decay the
    interval back toward the configured budget. A symbol is only written into
    `failures` after its retries are spent.
  * **Resumability.** The default is stale-only: take the benchmark's last bar
    as the target session and skip any ticker whose CSV already ends on or after
    it. A rerun after a partial failure costs seconds, not minutes.
  * **A progress surface.** Every phase writes `{state, phase, done, total,
    rate, eta_seconds, failures, started_at, updated_at}` to a status file, so
    a detached run can be watched and the CLI can report where it is.

The manifest is rebuilt once at the end, through the study's own writer, from
the **whole** universe — a `--limit` run is a size on the request batch, never a
reason to drop 900 tickers of provenance.

Usage:
    backend/.venv/bin/python scripts/fetch_market.py [--workers 6] [--rate 5]
        [--limit N] [--force] [--stale-only] [--status-file PATH] [--json]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]  # backend/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import DATA_DIR  # noqa: E402

STATUS_PATH = DATA_DIR / "fetch-status.json"


# ── paths ────────────────────────────────────────────────────────────────────
def default_study_root() -> Path:
    """The study checkout, resolved without importing app.plan.

    Importing the plan package initialises its active bar source, which would
    key a warmed plan to whatever source was live at import time. Keep this
    lookup local, and honour the same override the sync uses.
    """
    override = os.getenv("TRADING_DOCS_DIR")
    if override:
        return Path(override)
    return ROOT.parents[1] / "trading-backtest-docs"


def load_study(study_root: Path) -> ModuleType:
    """Import the study's own fetcher by file path.

    Cached per resolved path: the module binds RAW/MANIFEST_JSON at import, so a
    second root must get a second module rather than the first one's globals.
    """
    script = Path(study_root).expanduser().resolve() / "src" / "fetch_ohlcv.py"
    if not script.exists():
        raise RuntimeError(f"the study fetcher is missing at {script}")
    key = f"_study_fetch_ohlcv:{script}"
    cached = sys.modules.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(key, script)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot import the study fetcher at {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


# ── status ───────────────────────────────────────────────────────────────────
def write_status(path: Path | str, payload: dict[str, Any]) -> None:
    """Merge `payload` into the status file, atomically.

    Never raises: a status file that cannot be written must not fail a fetch
    that is otherwise healthy.
    """
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        existing.update(payload)
        existing["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(existing, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


# ── the rate gate ────────────────────────────────────────────────────────────
class RateGate:
    """One request budget shared by every worker.

    Slots are reserved on a monotonic clock inside a lock, so N workers queue
    for request starts instead of bursting. A 429 widens the interval for all of
    them, bounded at `cap_factor` times the configured interval; successes decay
    it back toward the baseline.
    """

    def __init__(
        self,
        rate: float,
        *,
        cap_factor: float = 8.0,
        widen: float = 1.6,
        decay: float = 0.97,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._baseline = 1.0 / rate if rate and rate > 0 else 0.0
        self._cap = max(self._baseline * cap_factor, 2.0 if self._baseline == 0 else 0.0)
        self._widen = widen
        self._decay = decay
        self._interval = self._baseline
        self._next = 0.0

    @property
    def interval(self) -> float:
        with self._lock:
            return self._interval

    @property
    def baseline(self) -> float:
        return self._baseline

    def acquire(self) -> float:
        """Block until this caller's slot opens; return the interval it waited on."""
        with self._lock:
            now = self._clock()
            slot = self._next if self._next > now else now
            self._next = slot + self._interval
            interval = self._interval
        wait = slot - self._clock()
        if wait > 0:
            self._sleep(wait)
        return interval

    def rate_limited(self) -> float:
        """Widen the interval and hold every worker off for one widened slot."""
        with self._lock:
            widened = max(self._interval * self._widen, self._baseline, 0.05)
            self._interval = min(widened, self._cap)
            self._next = max(self._next, self._clock() + self._interval)
            return self._interval

    def ok(self) -> None:
        """A success: decay a widened interval back toward the configured budget."""
        with self._lock:
            if self._interval > self._baseline:
                self._interval = max(self._baseline, self._interval * self._decay)


# ── the fetcher ──────────────────────────────────────────────────────────────
_FAILED = "failed"
_OK = "ok"
_SKIP = "skipped"
_STALE = "stale_response"
_RETRY = "retry"
_ABORT = "abort"

# Upstream failures a second attempt can actually fix. The manifest's own
# failure list carries `HTTP 0` entries from dropped connections; those used to
# be recorded as permanent on the first try.
_TRANSIENT = ("HTTP 0", "HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
              "timeout", "timed out", "Connection", "Temporary failure")


def _looks_transient(detail: str) -> bool:
    return any(marker in detail for marker in _TRANSIENT)


def _frame_last_date(frame: Any) -> date | None:
    """The newest bar in a fetched frame, or None when it has no usable date."""
    try:
        column = frame["date"]
    except (KeyError, TypeError):
        return None
    dates: list[date] = []
    for value in column:
        raw = str(value)[:10]
        try:
            dates.append(date.fromisoformat(raw))
        except ValueError:
            continue
    return max(dates) if dates else None


def _last_csv_date(path: Path) -> date | None:
    """The last date in a ticker CSV, read from the tail rather than the file."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 256))
            tail = handle.read().decode("utf-8", "ignore").strip().splitlines()
    except OSError:
        return None
    if not tail:
        return None
    raw = tail[-1].split(",")[0][:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


class Fetcher:
    """Drive a study-shaped `fetch_one` from a pool, with one shared budget.

    Depends on an interface, not on the study module: `fetch_one(symbol) -> frame`
    plus the two exception classes it raises. The real wiring is `for_study`.
    """

    def __init__(
        self,
        *,
        raw_dir: Path,
        fetch_one: Callable[[str], Any],
        symbols: Iterable[str],
        benchmark: str,
        rate_limited: tuple[type[BaseException], ...],
        no_data: tuple[type[BaseException], ...],
        write_manifest: Callable[[list[str], dict[str, str]], int] | None = None,
        workers: int = 6,
        rate: float = 5.0,
        attempts: int = 3,
        max_rate_limits: int = 30,
        stale_only: bool = True,
        status_path: Path | str | None = STATUS_PATH,
        writing: Callable[[Any, Path], Any] | None = None,
        gate: RateGate | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._raw = Path(raw_dir)
        self._fetch_one = fetch_one
        self._universe = sorted({s for s in symbols if s})
        self._benchmark = benchmark
        self._rate_limited = rate_limited
        self._no_data = no_data
        self._write_manifest = write_manifest
        self._workers = max(1, int(workers))
        self._attempts = max(0, int(attempts))
        self._max_rate_limits = max(1, int(max_rate_limits))
        self._stale_only = stale_only
        self._status_path = status_path
        self._write_csv = writing or self._default_write
        self._gate = gate or RateGate(rate, clock=clock, sleep=sleep)
        self._clock = clock
        self._lock = threading.Lock()
        self._consecutive_limits = 0
        self._aborted = False
        self._last_emit = 0.0
        self._target: date | None = None

    # ── io ───────────────────────────────────────────────────────────────────
    @staticmethod
    def _default_write(frame: Any, path: Path) -> None:
        """The study's own CSV shape, byte for byte."""
        frame.to_csv(path, index=False, float_format="%.6g")

    def _emit(self, payload: dict[str, Any], *, force: bool = False) -> None:
        if not self._status_path:
            return
        now = self._clock()
        if not force and (now - self._last_emit) < 0.5:
            return
        self._last_emit = now
        write_status(self._status_path, payload)

    def _status(
        self,
        *,
        state: str,
        done: int,
        total: int,
        fetched: int,
        skipped: int,
        failures: dict[str, str],
        started_at_iso: str,
        elapsed: float,
        target: str | None,
        force: bool = False,
    ) -> None:
        rate = (done / elapsed) if elapsed > 0 else 0.0
        remaining = max(0, total - done)
        self._emit(
            {
                "state": state,
                "phase": "fetch",
                "pid": os.getpid(),
                "done": done,
                "total": total,
                "fetched": fetched,
                "skipped": skipped,
                "failures": len(failures),
                "rate": round(rate, 2),
                "eta_seconds": round(remaining / rate, 1) if rate > 0 else None,
                "target_session": target,
                "workers": self._workers,
                "interval": round(self._gate.interval, 3),
                "aborted": self._aborted,
                "started_at": started_at_iso,
            },
            force=force,
        )

    # ── one symbol ───────────────────────────────────────────────────────────
    def _one(self, symbol: str, *, force: bool) -> tuple[str, str | None]:
        """Fetch one symbol: ok, skipped, retry (rate limited) or failed."""
        path = self._raw / f"{symbol}.csv"
        if not force and self._stale_only and symbol != self._benchmark:
            target = self._target
            if target is not None and path.exists():
                last = _last_csv_date(path)
                if last is not None and last >= target:
                    return _SKIP, None
        if self._aborted:
            return _ABORT, None
        # One slot per symbol, not per HTTP request: the study's `fetch_one`
        # retries across two hosts internally, and its own backoff sleeps are
        # charged to this worker alone.
        self._gate.acquire()
        try:
            frame = self._fetch_one(symbol)
        except self._rate_limited:
            with self._lock:
                self._consecutive_limits += 1
                hits = self._consecutive_limits
            self._gate.rate_limited()
            if hits > self._max_rate_limits:
                self._aborted = True
            return _RETRY, "rate limited"
        except self._no_data as exc:
            with self._lock:
                self._consecutive_limits = 0
            self._gate.ok()
            return _FAILED, f"NoData: {exc}"
        except Exception as exc:  # noqa: BLE001 - one symbol never sinks the pull
            with self._lock:
                self._consecutive_limits = 0
            detail = str(exc)[:160]
            if _looks_transient(detail):
                # A dropped connection is the same signal as a 429 for pacing
                # purposes: widen, then let the retry budget decide.
                self._gate.rate_limited()
                return _RETRY, detail
            self._gate.ok()
            return _FAILED, detail
        # A response that ends *before* the cached file is not an update: Yahoo
        # sometimes serves an older or truncated window (measured on ^JKSE, whose
        # 2026-12-08 bar a short response deleted). The CSV is the transport of
        # record, so bars are never taken away by a fetch that is merely more
        # recent in wall-clock time.
        cached_last = _last_csv_date(path)
        new_last = _frame_last_date(frame)
        if cached_last is not None and new_last is not None and new_last < cached_last:
            self._gate.ok()
            return _STALE, f"upstream ends {new_last}; cache ends {cached_last}"
        try:
            self._write_csv(frame, path)
        except OSError as exc:
            return _FAILED, f"write failed: {exc}"
        with self._lock:
            self._consecutive_limits = 0
        self._gate.ok()
        return _OK, None

    # ── the run ──────────────────────────────────────────────────────────────
    def run(self, *, force: bool = False, limit: int | None = None) -> dict[str, Any]:
        """Fetch `limit` symbols (benchmark first), then rebuild the manifest.

        Returns the run's numbers; the same payload lands in the status file and
        in `main`'s JSON line.
        """
        self._raw.mkdir(parents=True, exist_ok=True)
        started = self._clock()
        started_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        picked = list(self._universe)
        if limit:
            picked = picked[: max(1, int(limit))]
            if self._benchmark in self._universe and self._benchmark not in picked:
                picked.insert(0, self._benchmark)
        self._target = None
        self._aborted = False
        self._consecutive_limits = 0
        failures: dict[str, str] = {}
        fetched = skipped = stale = done = 0
        total = len(picked)
        attempts: dict[str, int] = {}
        queue = [s for s in picked if s != self._benchmark]

        # The benchmark first: it is the exchange calendar, and its last bar is
        # the session every other ticker is judged fresh against. It is always
        # refreshed, never skipped on staleness, because the target comes from it.
        if self._benchmark in picked:
            state, detail = self._one(self._benchmark, force=True)
            if state == _OK:
                fetched += 1
                done += 1
            elif state == _STALE:
                # The calendar stays the cache's own last bar, which is what the
                # target read below uses; the refusal is reported, not hidden.
                stale += 1
                done += 1
            elif state == _RETRY:
                attempts[self._benchmark] = 1
                queue.insert(0, self._benchmark)
            else:
                failures[self._benchmark] = detail or "failed"
                done += 1
            self._target = _last_csv_date(self._raw / f"{self._benchmark}.csv")
            self._status(
                state="running",
                done=done,
                total=total,
                fetched=fetched,
                skipped=skipped,
                failures=failures,
                started_at_iso=started_iso,
                elapsed=self._clock() - started,
                target=self._target.isoformat() if self._target else None,
                force=True,
            )

        while queue and not self._aborted:
            retry: list[str] = []
            budget = min(self._workers, max(1, len(queue)))
            with ThreadPoolExecutor(max_workers=budget) as pool:
                futures = {
                    pool.submit(self._one, symbol, force=force): symbol for symbol in queue
                }
                for future in as_completed(futures):
                    symbol = futures[future]
                    state, detail = future.result()
                    if state == _OK:
                        fetched += 1
                        done += 1
                    elif state == _SKIP:
                        skipped += 1
                        done += 1
                    elif state == _STALE:
                        stale += 1
                        done += 1
                    elif state == _RETRY:
                        attempts[symbol] = attempts.get(symbol, 0) + 1
                        if self._aborted:
                            # The run stopped mid-pull: the shortfall is the
                            # `aborted` verdict, not a heap of fake failures.
                            continue
                        if attempts[symbol] <= self._attempts:
                            retry.append(symbol)
                        else:
                            failures[symbol] = detail or "rate limited"
                            done += 1
                    elif state == _ABORT:
                        continue
                    else:
                        failures[symbol] = detail or "failed"
                        done += 1
                    self._status(
                        state="aborted" if self._aborted else "running",
                        done=done,
                        total=total,
                        fetched=fetched,
                        skipped=skipped,
                        failures=failures,
                        started_at_iso=started_iso,
                        elapsed=self._clock() - started,
                        target=self._target.isoformat() if self._target else None,
                    )
            queue = retry

        manifest = None
        if self._write_manifest is not None:
            try:
                manifest = self._write_manifest(self._universe, failures)
            except Exception as exc:  # noqa: BLE001 - the CSVs are still good
                failures["__manifest__"] = str(exc)[:160]

        elapsed = self._clock() - started
        result = {
            "ok": not self._aborted,
            "state": "aborted" if self._aborted else "done",
            "phase": "fetch",
            "done": done,
            "total": total,
            "fetched": fetched,
            "skipped": skipped,
            "stale_responses": stale,
            "failures": len(failures),
            "failed_sample": sorted(failures)[:10],
            "rate": round(done / elapsed, 2) if elapsed > 0 else 0.0,
            "eta_seconds": 0.0,
            "seconds": round(elapsed, 1),
            "target_session": self._target.isoformat() if self._target else None,
            "manifest_symbols": manifest,
            "workers": self._workers,
        }
        self._status(
            state=result["state"],
            done=done,
            total=total,
            fetched=fetched,
            skipped=skipped,
            failures=failures,
            started_at_iso=started_iso,
            elapsed=elapsed,
            target=result["target_session"],
            force=True,
        )
        return result


def for_study(study_root: Path, **kwargs: Any) -> Fetcher:
    """A Fetcher wired to the study's own transport, parse and manifest writer."""
    study = load_study(study_root)
    return Fetcher(
        raw_dir=study.RAW,
        fetch_one=study.fetch_one,
        symbols=study.read_symbols(),
        benchmark=study.BENCHMARK,
        rate_limited=(study.RateLimited,),
        no_data=(study.NoData,),
        write_manifest=study.write_manifest,
        **kwargs,
    )


# ── cli ──────────────────────────────────────────────────────────────────────
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Parallel, resumable Yahoo OHLCV fetch into the study's CSV cache.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--study-root", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=6, help="concurrent fetchers")
    parser.add_argument("--rate", type=float, default=5.0, help="requests per second, all workers")
    parser.add_argument("--limit", type=int, default=None, help="fetch at most N symbols (testing)")
    parser.add_argument("--force", action="store_true", help="refetch even a CSV already current")
    parser.add_argument(
        "--all",
        action="store_true",
        help="ignore staleness (same as --force); kept for symmetry with the study",
    )
    parser.add_argument("--attempts", type=int, default=3, help="retries for a rate-limited symbol")
    parser.add_argument(
        "--max-rate-limits",
        type=int,
        default=30,
        help="consecutive 429s before the run stops (the cache is kept and stale-only resumes)",
    )
    parser.add_argument("--status-file", type=Path, default=STATUS_PATH)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    study_root = (args.study_root or default_study_root()).expanduser().resolve()
    fetcher = for_study(
        study_root,
        workers=args.workers,
        rate=args.rate,
        attempts=args.attempts,
        max_rate_limits=args.max_rate_limits,
        stale_only=not (args.force or args.all),
        status_path=args.status_file,
    )
    result = fetcher.run(force=args.force or args.all, limit=args.limit)
    result["study_root"] = str(study_root)
    if args.json:
        print(json.dumps(result, default=str))
    else:
        print(
            f"fetched {result['fetched']} / skipped {result['skipped']} / "
            f"stale-response {result['stale_responses']} / "
            f"failed {result['failures']} in {result['seconds']}s "
            f"({result['rate']}/s) · session {result['target_session']} · "
            f"{result['manifest_symbols']} tickers in the manifest"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
