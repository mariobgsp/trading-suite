"""Replay the shipped chain and measure the quality overlay on real bars.

    backend/.venv/bin/python scripts/detection_report.py [--json]

Writes `backend/data/detection.json`, which the Ideas endpoint quotes. The
numbers are measured, never asserted: the script enters at the next open and
uses the study's own 13/35/95 exit.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.plan import detection  # noqa: E402
import app.plan as planner  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="print the report JSON")
    args = ap.parse_args()
    source, label = planner._active
    frames = planner._load(source, label)
    report = detection.build_report(frames)
    if args.json:
        print(json.dumps(report, indent=2))
        return
    base = report["variants"]["all"]
    print(f"signals {report['signals']}  {report['first_session']} .. {report['last_session']}")
    print(f"baseline win {base['win_rate']:.1%}  target {base['target_rate']:.1%}  "
          f"avg {base['avg_ret_pct']:+.2f}%  PF {base['profit_factor']}")
    for key, row in report["variants"].items():
        if key == "all" or not row["signals"]:
            continue
        print(f"{key:26s} n={row['signals']:5d}  win {row['win_rate']:.1%}  "
              f"target {row['target_rate']:.1%}  avg {row['avg_ret_pct']:+.2f}%  "
              f"PF {row['profit_factor']}")
    print(f"selected {report['selected']}  uplift {report['uplift_win_rate']}")
    print(f"wrote {detection.REPORT_PATH}")


if __name__ == "__main__":
    main()
