"""End-to-end timing for the scanner/plan pipeline on the study's real bars.

Measures, in order:

  frames_load      StudyBars.load() - 887 CSV reads + cleaning
  scan_compute     plan._scan() - the full universe pass, no SQLite cache
  scan_total_cold  plan.scan_payload() on an empty computed cache
  scan_total_warm  plan.scan_payload() served from SQLite
  plan_compute     plan.plan() - the screen + candidate history
  plan_total_cold  plan.plan_payload() on an empty computed cache
  plan_total_warm  plan.plan_payload() served from SQLite

Payload byte sizes are printed beside the timings so a latency win that is
really a smaller response is visible. `--profile` additionally writes cProfile
tables for scan_compute and plan_compute.

Usage:
    backend/.venv/bin/python backend/scripts/bench_plan.py [--profile]
"""

from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import statistics
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))


def _time(fn, repeats: int = 1) -> tuple[float, object]:
    samples = []
    result = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        result = fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples), result


def _size(obj) -> int:
    return len(json.dumps(obj, separators=(",", ":"), default=str).encode())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", action="store_true")
    ap.add_argument("--repeats", type=int, default=1)
    args = ap.parse_args()

    from app import computed_cache
    from app import plan as P

    computed_cache.clear("plan")
    computed_cache.clear("scan")

    source, label = P._active
    print(f"source: {type(source).__name__} ({label})")
    ms, frames = _time(lambda: P._load(source, label))
    print(f"frames_load      {ms:10.1f} ms  {len(frames.bars)} names")

    ms_scan, _ = _time(P._scan, args.repeats)
    print(f"scan_compute     {ms_scan:10.1f} ms")

    if args.profile:
        prof = cProfile.Profile()
        prof.enable()
        P._scan()
        prof.disable()
        pstats.Stats(prof).sort_stats("cumulative").print_stats(25)

    ms, payload = _time(P.scan_payload)
    print(f"scan_total_cold  {ms:10.1f} ms  {_size(payload)/1e6:6.2f} MB  {len(payload.get('rows', []))} rows")
    ms, payload_warm = _time(P.scan_payload, max(3, args.repeats))
    print(f"scan_total_warm  {ms:10.1f} ms  {_size(payload_warm)/1e6:6.2f} MB")

    ms_plan, plan = _time(P.plan, args.repeats)
    print(f"plan_compute     {ms_plan:10.1f} ms")
    if args.profile:
        prof = cProfile.Profile()
        prof.enable()
        P.plan()
        prof.disable()
        pstats.Stats(prof).sort_stats("cumulative").print_stats(25)

    ms, pplan = _time(P.plan_payload)
    print(f"plan_total_cold  {ms:10.1f} ms  {_size(pplan.as_dict() if hasattr(pplan,'as_dict') else pplan)/1e6:6.2f} MB")
    ms, pplan_warm = _time(P.plan_payload, max(3, args.repeats))
    body = pplan_warm.as_dict() if hasattr(pplan_warm, "as_dict") else pplan_warm
    print(f"plan_total_warm  {ms:10.1f} ms  {_size(body)/1e6:6.2f} MB")

    ms, detail = _time(lambda: P.detail("BBCA"))
    print(f"detail_first     {ms:10.1f} ms  {_size(detail)/1e6:6.2f} MB")
    ms, detail2 = _time(lambda: P.detail("BBRI"))
    print(f"detail_second    {ms:10.1f} ms  {_size(detail2)/1e6:6.2f} MB")


if __name__ == "__main__":
    main()
