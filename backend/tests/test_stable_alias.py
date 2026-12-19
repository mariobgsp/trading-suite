"""Stable-alias contract for the Rust edge (core/src/main.rs).

The edge answers default plan/scanner reads from computed:stable:* rows in
the same SQLite cache, because it cannot rebuild the digest keys (they need
the data stamp, which only Python knows). These tests pin the three rules:
default requests stamp the alias, variant requests never do, and clearing a
namespace drops the alias with the digest keys.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app import computed_cache
from app import plan as planner


class _FakePlan:
    def __init__(self, number: int) -> None:
        self.number = number

    def as_dict(self) -> dict[str, Any]:
        return {"number": self.number}


class _StubSource:
    def __init__(self, stamp: str) -> None:
        self._stamp = stamp

    def load(self, codes):
        raise AssertionError("the alias test must not load bars")

    def stamp(self) -> str:
        return self._stamp


def _alias(namespace: str, version: str) -> str:
    return f"computed:stable:{namespace}:{version}"


def test_default_plan_stamps_stable_alias_and_clear_drops_it(monkeypatch):
    computed_cache.clear("plan")
    previous = planner._active
    monkeypatch.setattr(planner, "plan", lambda as_of=None, exit_method=None: _FakePlan(7))
    try:
        planner.set_source(_StubSource("snapshot-alias"), "alias-test")
        assert planner.plan_payload() == {"number": 7}
        hit = computed_cache.read(_alias("plan", planner.PLAN_CACHE_VERSION), 3600)
        assert hit is not None and hit[0] == {"number": 7}

        # A variant request (a replayed session) must not restamp the alias.
        planner.plan_payload(as_of=date(2026, 1, 5))
        hit = computed_cache.read(_alias("plan", planner.PLAN_CACHE_VERSION), 3600)
        assert hit is not None and hit[0] == {"number": 7}

        computed_cache.clear("plan")
        assert computed_cache.read(_alias("plan", planner.PLAN_CACHE_VERSION), 3600) is None
    finally:
        planner.set_source(*previous)
        computed_cache.clear("plan")


def test_variant_only_plan_never_stamps_the_alias(monkeypatch):
    computed_cache.clear("plan")
    previous = planner._active
    monkeypatch.setattr(planner, "plan", lambda as_of=None, exit_method=None: _FakePlan(3))
    try:
        planner.set_source(_StubSource("snapshot-variant"), "alias-test-2")
        planner.plan_payload(exit_method="some-other-exit")
        assert computed_cache.read(_alias("plan", planner.PLAN_CACHE_VERSION), 3600) is None
    finally:
        planner.set_source(*previous)
        computed_cache.clear("plan")


def test_scan_alias_carries_no_freshness(monkeypatch):
    computed_cache.clear("scan")
    previous = planner._active
    monkeypatch.setattr(planner, "_scan", lambda as_of=None: {"as_of": "2026-11-06", "rows": []})
    monkeypatch.setattr(planner, "expected_last_session", lambda now=None: date(2026, 11, 6))
    try:
        planner.set_source(_StubSource("scan-alias"), "alias-test-3")
        first = planner.scan_payload()
        assert first["freshness"]["stale"] is False
        hit = computed_cache.read(_alias("scan", planner.SCAN_CACHE_VERSION), 3600)
        assert hit is not None
        assert "freshness" not in hit[0], "the persisted alias must not own the clock"
        computed_cache.clear("scan")
        assert computed_cache.read(_alias("scan", planner.SCAN_CACHE_VERSION), 3600) is None
    finally:
        planner.set_source(*previous)
        computed_cache.clear("scan")
