"""Freeze the plan/scanner/detail payloads before a refactor, then diff after.

    backend/.venv/bin/python backend/scripts/golden_snapshot.py save /tmp/opencode/before.json
    backend/.venv/bin/python backend/scripts/golden_snapshot.py diff /tmp/opencode/before.json

Only deterministic fields are kept: timing counters (`seconds`,
`panel_seconds`) and the wall-clock freshness block are removed. Everything
else is compared exactly, so a rewrite either reproduces the numbers or is
caught.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

VOLATILE = {"freshness", "seconds", "panel_seconds", "generated_at", "saved_at", "age_seconds"}


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def build() -> dict:
    from app import plan as P

    scan = scrub(P._scan())
    plan = scrub(P.plan().as_dict())
    details = {}
    for code in ("BBCA", "BBRI", "TLKM", "ANTM", "ADRO"):
        try:
            details[code] = scrub(P.detail(code))
        except Exception as exc:  # noqa: BLE001 - a missing name must not hide the rest
            details[code] = {"error": str(exc)}
    return {"scan": scan, "plan": plan, "detail": details}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["save", "diff"])
    ap.add_argument("path")
    args = ap.parse_args()
    current = build()
    path = Path(args.path)
    if args.action == "save":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=1, sort_keys=True, default=str))
        print(f"saved {path} ({path.stat().st_size/1e6:.2f} MB)")
        return
    before = json.loads(path.read_text())
    if before == current:
        print("IDENTICAL")
        return
    # Find the first divergence rather than dumping two megabyte blobs.
    def walk(a, b, at=""):
        if type(a) is not type(b):
            return f"{at}: type {type(a).__name__} -> {type(b).__name__}"
        if isinstance(a, dict):
            for k in sorted(set(a) | set(b)):
                if k not in a:
                    return f"{at}.{k}: added"
                if k not in b:
                    return f"{at}.{k}: removed"
                found = walk(a[k], b[k], f"{at}.{k}")
                if found:
                    return found
            return None
        if isinstance(a, list):
            if len(a) != len(b):
                return f"{at}: length {len(a)} -> {len(b)}"
            for i, (x, y) in enumerate(zip(a, b)):
                found = walk(x, y, f"{at}[{i}]")
                if found:
                    return found
            return None
        if a != b:
            return f"{at}: {a!r} -> {b!r}"
        return None

    print("DIFF " + str(walk(before, current)))
    raise SystemExit(1)


if __name__ == "__main__":
    main()
