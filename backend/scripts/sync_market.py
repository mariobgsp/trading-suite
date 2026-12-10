"""Weekly Yahoo → local SQLite snapshot, then warm the persisted plan.

Run it from the repository root:

    ./trading-suite sync-data              # parallel fetch, import, warm
    ./trading-suite sync-data --no-fetch   # import the current study CSVs only
    ./trading-suite sync-data --background # detach and return immediately
    ./trading-suite sync-data --study-fetch  # the study's serial script instead

The study remains the transport of record: its own curl/UA/adjustment code and
its resumable manifest. `scripts/fetch_market.py` imports that code and runs it
from a thread pool behind one rate budget, so the parse math, the CSV bytes and
the manifest's sha256 cannot drift while the wall time drops from ~19 minutes to
minutes. Pass `--study-fetch` to shell out to the study's serial script instead.

The run is exclusive: a second sync while the first is alive exits with code 3
instead of interleaving two full snapshots.

Progress lands in `backend/data/sync-status.json`, one phase at a time, so
`./trading-suite sync-status` can report where a detached run is.

The command surface emits one JSON line with `state` one of:

  background, running, success, failed, lock_busy, fetch_failed, repair_failed,
  import_failed, warm_failed

`running` is the initial stderr line (or the terminal result's own `state`);
`background` is what a detached parent prints before exiting 0. The others are
the terminal result.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_market  # noqa: E402  (sibling script, same directory)

from app import market_store  # noqa: E402
from app.config import DATA_DIR, LOGS_DIR  # noqa: E402

LOCK_PATH = DATA_DIR / "market-sync.lock"
STATUS_PATH = DATA_DIR / "sync-status.json"


def _default_study_root() -> Path:
    """Resolve the study checkout without importing app.plan.

    Importing the plan package here would initialise its active bar source
    before the import, so the warmed plan would be keyed to the old CSV source
    instead of the store. Keep this path resolution local (the shape lives in
    fetch_market, which also never imports app.plan).
    """
    return fetch_market.default_study_root()


def _status(**payload: object) -> None:
    """Merge one phase into the sync status file, with this process's pid."""
    payload.setdefault("pid", os.getpid())
    fetch_market.write_status(STATUS_PATH, payload)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study-root", type=Path, default=_default_study_root())
    parser.add_argument("--no-fetch", action="store_true", help="import the existing CSVs only")
    parser.add_argument(
        "--no-repair",
        action="store_true",
        help="skip the study's phantom-bar repair before importing",
    )
    parser.add_argument(
        "--study-fetch",
        action="store_true",
        help="shell out to the study's serial src/fetch_ohlcv.py instead of the parallel fetcher",
    )
    parser.add_argument("--workers", type=int, default=6, help="concurrent fetchers")
    parser.add_argument(
        "--rate", type=float, default=5.0, help="requests per second across all workers"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="refetch every ticker instead of only the ones behind the benchmark",
    )
    parser.add_argument("--sleep", type=float, default=0.7, help="--study-fetch: seconds between requests")
    parser.add_argument("--limit", type=int, default=None, help="fetch at most N symbols (testing)")
    parser.add_argument(
        "--attempts", type=int, default=3, help="retries for a rate-limited symbol"
    )
    parser.add_argument(
        "--max-rate-limits",
        type=int,
        default=30,
        help="consecutive 429s before the fetch stops (the cache is kept)",
    )
    parser.add_argument("--no-warm", action="store_true", help="import but do not compute the plan")
    parser.add_argument(
        "--background",
        action="store_true",
        help="detach, print the pid and log path, and exit 0 immediately",
    )
    parser.add_argument("--json", action="store_true")
    return parser


def _lock():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_PATH, "w")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def _spawn_background(argv: list[str]) -> dict[str, object]:
    """Re-run this script without `--background`, detached from the terminal.

    `start_new_session=True` is the part that survives the shell: the child
    leaves the controlling terminal's process group, so closing the window does
    not SIGHUP the sync. stdout/stderr go to logs/sync.log, which
    `sync-status` tails.
    """
    log_path = LOGS_DIR / "sync.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        *[arg for arg in argv if arg != "--background"],
    ]
    with open(log_path, "a", encoding="utf-8") as log:
        process = subprocess.Popen(  # noqa: S603 - fixed interpreter, own script
            command,
            cwd=str(ROOT.parent),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return {
        "ok": True,
        "state": "background",
        "pid": process.pid,
        "log": str(log_path),
        "status": str(STATUS_PATH),
    }


def _fetch(study_root: Path, args: argparse.Namespace) -> dict[str, object]:
    """Pull the CSVs: the parallel fetcher by default, the study script on request."""
    if args.study_fetch:
        script = study_root / "src" / "fetch_ohlcv.py"
        if not script.exists():
            raise RuntimeError(f"the study fetcher is missing at {script}")
        if args.limit is not None:
            # Measured: the study script rebuilds its manifest from the limited
            # symbol set, so a --limit run there drops the rest of the universe
            # from `data/meta/manifest.json`. The parallel fetcher always
            # rewrites the manifest from all 941 seed symbols.
            print(
                "warning: --study-fetch --limit shrinks the study manifest to the "
                "limited set; the parallel fetcher keeps it whole",
                file=sys.stderr,
            )
        command = [sys.executable, "-u", str(script), "--force", "--sleep", str(args.sleep)]
        if args.limit is not None:
            command.extend(["--limit", str(args.limit)])
        subprocess.run(command, cwd=str(study_root), check=True)
        return {"fetcher": "study"}

    fetcher = fetch_market.for_study(
        study_root,
        workers=args.workers,
        rate=args.rate,
        attempts=args.attempts,
        max_rate_limits=args.max_rate_limits,
        status_path=STATUS_PATH,
    )
    return {"fetcher": "parallel", **fetcher.run(force=args.force, limit=args.limit)}


def _repair_phantoms(study_root: Path) -> None:
    """Run the study's own offline repair before importing.

    A fresh 5-year fetch can leave an old ticker file with rows before the
    benchmark's new start. The study's repair drops the degenerate rows and
    refreshes the manifest; without it the plan correctly refuses the source
    with DATA_UNSAFE (no_phantom_bars).
    """
    script = study_root / "scripts" / "repair_phantom_bars.py"
    if not script.exists():
        return
    subprocess.run([sys.executable, str(script), "--apply"], cwd=str(study_root), check=True)


def _warm_plan() -> dict:
    from app import plan

    # The store changed: drop both the in-memory frames and the persisted plan.
    plan.invalidate()
    started = time.time()
    payload = plan.plan_payload()
    return {
        "seconds": round(time.time() - started, 2),
        "as_of": payload.get("as_of"),
        "source": payload.get("source"),
        "cached": True,
    }


def _paper_line(step: dict[str, object]) -> str:
    """One line a timer log can be read from: orders, fills, watermark."""
    orders = step.get("orders")
    settle = step.get("settle")
    created = len(orders["created"]) if isinstance(orders, dict) and orders.get("created") else 0
    fills = len(settle["fills"]) if isinstance(settle, dict) and settle.get("fills") else 0
    through = settle.get("settled_through") if isinstance(settle, dict) else None
    return f"paper book: {created} order(s), {fills} fill(s), settled through {through}"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(argv)
    if args.background:
        print(json.dumps(_spawn_background(argv), default=str))
        return 0

    study_root = args.study_root.expanduser().resolve()
    started = time.time()
    lock = _lock()
    if lock is None:
        _status(state="lock_busy", phase="failed", error="another sync is already running")
        print(
            json.dumps(
                {"ok": False, "state": "lock_busy", "error": "another sync is already running"}
            )
        )
        return 3
    result: dict = {"ok": False, "state": "running", "study_root": str(study_root)}
    _status(
        state="running",
        phase="fetch" if not args.no_fetch else "import",
        ok=False,
        error=None,
        failures=0,
        done=None,
        total=None,
        rate=None,
        eta_seconds=None,
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        fetcher="study" if args.study_fetch else "parallel",
    )
    try:
        if not args.no_fetch:
            print(f"syncing Yahoo data through {study_root}", file=sys.stderr)
            try:
                result["fetch"] = _fetch(study_root, args)
            except subprocess.CalledProcessError as exc:
                result["state"] = "fetch_failed"
                result["error"] = f"the study fetch failed with exit code {exc.returncode}"
                _status(state="failed", phase="fetch", error=result["error"])
                print(json.dumps(result, default=str))
                return 1
            except RuntimeError as exc:
                result["state"] = "fetch_failed"
                result["error"] = str(exc)
                _status(state="failed", phase="fetch", error=str(exc))
                print(json.dumps(result, default=str))
                return 1
            result["fetched"] = True
        else:
            result["fetched"] = False

        if not args.no_repair:
            _status(state="running", phase="repair")
            try:
                _repair_phantoms(study_root)
                result["repaired"] = True
            except subprocess.CalledProcessError as exc:
                result["state"] = "repair_failed"
                result["error"] = f"the phantom repair failed with exit code {exc.returncode}"
                _status(state="failed", phase="repair", error=result["error"])
                print(json.dumps(result, default=str))
                return 1

        _status(state="running", phase="import")
        try:
            snapshot = market_store.import_study(study_root)
        except Exception as exc:  # noqa: BLE001 - distinguish the import from the fetch
            result["state"] = "import_failed"
            result["error"] = str(exc)
            _status(state="failed", phase="import", error=str(exc))
            print(json.dumps(result, default=str))
            return 1
        result["snapshot"] = snapshot
        result["db"] = str(market_store.MARKET_DB)
        if not snapshot:
            raise RuntimeError("the import produced no snapshot")
        print(
            f"imported {snapshot.get('symbols')} symbols / {snapshot.get('rows')} rows "
            f"as of {snapshot.get('as_of')}",
            file=sys.stderr,
        )

        if not args.no_warm:
            print("warming the persisted plan", file=sys.stderr)
            _status(state="running", phase="warm")
            try:
                result["plan"] = _warm_plan()
            except Exception as exc:  # noqa: BLE001 - the data is valid even if the screen fails
                result["state"] = "warm_failed"
                result["plan_error"] = str(exc)
                _status(state="failed", phase="warm", error=str(exc))
                print(f"plan warm failed: {exc}", file=sys.stderr)
                return 1
            # The Ideas page quotes a measured win-rate lift; refresh it with
            # the same bars the plan just used.
            _status(state="running", phase="detection")
            try:
                from app.plan import _active, _load, detection

                report = detection.build_report(_load(*_active))
                result["detection"] = {
                    "signals": report.get("signals"),
                    "selected": report.get("selected"),
                    "uplift_win_rate": report.get("uplift_win_rate"),
                }
            except Exception as exc:  # noqa: BLE001 - the plan is still usable
                result["detection_error"] = str(exc)
                print(f"detection report failed: {exc}", file=sys.stderr)

        # The paper book runs here and nowhere else: orders come from the plan
        # just warmed, settlement fills them at the session open that arrived in
        # this snapshot. A failure is reported but does not fail the sync - the
        # bars are good even when the book cannot book them.
        paper_line = ""
        _status(state="running", phase="paper")
        try:
            from app import paper  # local: the sync must still import bars without pandas

            step = paper.step()
            result["paper"] = step
            paper_line = _paper_line(step)
        except Exception as exc:  # noqa: BLE001 - a paper failure is not a data failure
            result["paper_error"] = str(exc)
            print(f"paper book failed: {exc}", file=sys.stderr)

        result["ok"] = True
        result["state"] = "success"
        result["seconds"] = round(time.time() - started, 1)
        fetched = result.get("fetch") or {}
        degraded = isinstance(fetched, dict) and fetched.get("state") == "aborted"
        _status(
            state="success",
            phase="done",
            ok=True,
            error=None,
            degraded=degraded,
            seconds=result["seconds"],
            as_of=snapshot.get("as_of"),
            symbols=snapshot.get("symbols"),
            rows=snapshot.get("rows"),
            eta_seconds=0.0,
        )
        if args.json:
            print(json.dumps(result, default=str))
        else:
            print(
                f"synced {snapshot.get('symbols')} symbols, {snapshot.get('rows')} rows, "
                f"as of {snapshot.get('as_of')} in {result['seconds']}s"
            )
            if result.get("plan"):
                print(f"plan warm: {result['plan']['seconds']}s")
            if paper_line:
                print(paper_line)
        return 0
    except Exception as exc:  # noqa: BLE001 - one clear failure line for the timer
        result["state"] = "failed"
        result["error"] = str(exc)
        _status(state="failed", phase="done", ok=False, error=str(exc))
        print(json.dumps(result, default=str))
        return 1
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
