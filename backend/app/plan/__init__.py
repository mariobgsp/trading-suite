"""Tonight's plan, and the scanner that shows its universe.

The interface is four functions:

    plan()        the nightly answer - regime, candidates, watchlist, evidence
    scan_payload() every tradable name, with the screens it belongs to
    detail(code)  one name, with every gate's measured value and its geometry
    method_card() the rule chain and the measured proof, for the Method page

Everything a caller must know is here. The rule chain, the cost model, the
universe filters, the cross-sectional panels and the evidence lookup sit behind
the seam in `method.py`, `bars.py`, `screen.py`, `citations.py` and `model.py`.

Plans are memoised per (source, as-of, exit): a nightly screen is a full
universe pass, and the front end asks for it more than once.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import threading
from datetime import date, datetime
from typing import cast

import pandas as pd

from app import computed_cache

from . import citations as C
from . import idx as X
from . import method as M
from . import regimes as R
from . import screen as S
from . import verdict as V
from . import washout as W
from .bars import (
    COVERAGE_FLOOR,
    DATA_STALE_AFTER_DAYS,
    BarsSource,
    Frames,
    default_source,
    expected_last_session,
    load_frames,
)
from .model import Candidate, Evidence, Gate, Plan, Regime, WatchItem

log = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[tuple[str, str, str, str], Plan] = {}
_frames_cache: dict[str, Frames] = {}


def _load(source: BarsSource, label: str) -> Frames:
    with _lock:
        if label not in _frames_cache:
            _frames_cache[label] = load_frames(source)
    return _frames_cache[label]


def set_source(source: BarsSource, label: str) -> None:
    """Swap the bar adapter. Tests use this; production keeps the default."""
    with _lock:
        _frames_cache.pop(label, None)
        _cache.clear()
    global _active
    _active = (source, label)


_active: tuple[BarsSource, str] = (default_source(), "default")

# The persisted plan is the expensive part of startup: the screen is a full
# universe pass. The key carries the *data* stamp as well as the request, so a
# weekly refresh naturally produces a new key; the method version is bumped by
# hand when the rule chain changes.
# Codes: compute_error (the screen raised), cache_error (the artifact store
# raised). Both leave the in-memory plan path intact.
PLAN_CACHE_VERSION = "v3"  # v3: payload carries the washout signal case
PLAN_CACHE_TTL = int(os.getenv("PLAN_CACHE_TTL_SECONDS", str(8 * 86400)))
SCAN_CACHE_VERSION = "v6"  # v3: rows carry counted reversal support/resistance


def _source_stamp(source: BarsSource, label: str) -> str:
    stamp = getattr(source, "stamp", None)
    if callable(stamp):
        try:
            return str(stamp())
        except Exception as exc:  # noqa: BLE001 - a failed stamp must not break the plan
            log.warning("source %s has no readable stamp, using label: %s", label, exc)
    return label


def _stable_key(namespace: str, version: str) -> str:
    """The default-request alias the Rust edge serves (core/src/main.rs).

    The digest key needs the data stamp, which only this process can build;
    the edge cannot. So the current default payload is also stamped under a
    fixed alias, and the edge answers from it until its TTL claims it stale.
    """
    return f"computed:stable:{namespace}:{version}"


def _stamp_stable(namespace: str, version: str, payload: dict) -> None:
    try:
        computed_cache.write(_stable_key(namespace, version), payload)
    except Exception as exc:  # noqa: BLE001 - the alias is an optimisation, never a blocker
        log.warning("stable alias %s not stamped: %s", namespace, exc)


def _ensure_stable(namespace: str, version: str, payload: dict) -> None:
    """Backfill the alias from an existing digest-keyed hit (upgrade path)."""
    if not computed_cache.exists(_stable_key(namespace, version)):
        _stamp_stable(namespace, version, payload)


def plan_cache_key(as_of: date | None = None, exit_method: str | None = None) -> str:
    """The identity of one computed plan: data snapshot + request + method."""
    source, label = _active
    evidence = M.default_evidence()
    spec = M.family_spec(evidence.family)
    exit_name = exit_method or evidence.exit_method or M.DEFAULT_EXIT
    return computed_cache.make_key(
        "plan",
        PLAN_CACHE_VERSION,
        label,
        _source_stamp(source, label),
        as_of.isoformat() if as_of else "current",
        exit_name,
        spec.family,
        f"{S.MIN_TURNOVER_IDR:.0f}",
        f"{S.MAX_FROZEN_FRACTION:.2f}",
    )


def plan_payload(as_of: date | None = None, exit_method: str | None = None) -> dict:
    """The plan, persisted by data snapshot so a restart serves it without a screen.

    The cache is not a licence to serve old data: the key changes when the
    source's stamp changes (a weekly sync), and the old key is ignored. A cache
    miss computes once; the result is written before returning.
    """
    key = plan_cache_key(as_of, exit_method)
    cached = computed_cache.read(key, PLAN_CACHE_TTL)
    if cached is not None:
        payload, _meta = cached
        if as_of is None and exit_method is None:
            _ensure_stable("plan", PLAN_CACHE_VERSION, payload)
        return payload
    payload = plan(as_of, exit_method).as_dict()
    computed_cache.write(key, payload)
    if as_of is None and exit_method is None:
        _stamp_stable("plan", PLAN_CACHE_VERSION, payload)
    return payload


def invalidate() -> None:
    """Forget the cached plan so the next call re-reads bars and results.

    Call this after the study finishes a round, or after a manual refresh.
    """
    with _lock:
        _frames_cache.clear()
        _cache.clear()
    M.clear_cache()
    S.clear_history_cache()
    R.clear_cache()
    W.clear_cache()
    # The persisted plan belongs to the old data snapshot; drop it so a manual
    # refresh is not shadowed by the startup artifact.
    computed_cache.clear("plan")
    computed_cache.clear("scan")


def scan_cache_key(as_of: date | None = None) -> str:
    """The identity of one scanner payload: data snapshot, session, universe."""
    source, label = _active
    evidence = M.default_evidence()
    spec = M.family_spec(evidence.family)
    return computed_cache.make_key(
        "scan",
        SCAN_CACHE_VERSION,
        label,
        _source_stamp(source, label),
        as_of.isoformat() if as_of else "current",
        spec.family,
        f"{S.MIN_TURNOVER_IDR:.0f}",
        f"{S.MAX_FROZEN_FRACTION:.2f}",
    )


def _freshness(bars_session: date, now: datetime | None = None) -> dict[str, object]:
    """The wall clock's read on the tape (docs/accuracy-2026-11-14.md #8).

    Computed per request, never persisted: a cached clock reading is exactly
    the failure class this field exists to catch - a screen that keeps serving
    the same old session with every internal check green.
    """
    expected = expected_last_session(now)
    gap = (expected - bars_session).days
    return {
        "bars_session": bars_session.isoformat(),
        "expected_session": expected.isoformat(),
        "gap_days": gap,
        "budget_days": DATA_STALE_AFTER_DAYS,
        "stale": gap > DATA_STALE_AFTER_DAYS,
    }


def scan_payload(as_of: date | None = None) -> dict:
    """Every tradable name at one session, with the measured filters.

    Persisted like the plan: the universe pass is not free, and the scanner is
    the first page a reader opens. The cache key carries the data stamp and the
    universe thresholds, so a weekly sync or a floor change is not shadowed by
    an old artifact. Freshness is the one field the cache must never own, so
    it is read from the wall clock on every request and merged in here.
    """
    key = scan_cache_key(as_of)
    cached = computed_cache.read(key, PLAN_CACHE_TTL)
    if cached is not None:
        payload, _meta = cached
        if as_of is None:
            _ensure_stable("scan", SCAN_CACHE_VERSION, payload)
    else:
        payload = _scan(as_of)
        computed_cache.write(key, payload)
        if as_of is None:
            _stamp_stable("scan", SCAN_CACHE_VERSION, payload)
    payload = dict(payload)
    payload["freshness"] = _freshness(date.fromisoformat(str(payload["as_of"])))
    return payload


def _scan(as_of: date | None = None) -> dict:
    """Compute one scanner payload from the same bars and chain as the plan."""
    source, label = _active
    evidence = M.default_evidence()
    spec = M.family_spec(evidence.family)
    frames = _load(source, label)
    session = frames.as_of()
    if session is None or pd.isna(session):
        raise RuntimeError(f"no benchmark bars available from {label}")
    session = cast(pd.Timestamp, session)
    if as_of is not None and pd.Timestamp(as_of) < session:
        session = cast(pd.Timestamp, pd.Timestamp(as_of))

    regime, scored = S._score_universe(frames, session, spec)
    regime = dataclasses.replace(regime, measured_drift=R.band_drift(regime.band))

    cap_items = (
        S.cap_watch(frames, session, regime.breadth, limit=len(frames.bars))
        if regime.band == "capitulation"
        else ()
    )
    cap_codes = {item.ticker for item in cap_items}
    rows = S.scan_rows(
        scored,
        spec,
        cap_codes,
        bars=frames.bars,
        as_of=session,
        features=frames.features,
    )
    screens = S.screen_registry(
        regime,
        rows,
        M.corrected_evidence(),
        M.holdout(),
        R.capitulation_evidence() if regime.band == "capitulation" else None,
    )
    context = S.index_context(
        frames, session, [str(row["ticker"]) for row in rows], features=frames.features
    )

    return {
        "as_of": session.date().isoformat(),
        "session_label": session.date().strftime("%a %d %b %Y"),
        "next_session": S.next_session(session.date(), frames.sessions()).isoformat(),
        "source": frames.source,
        "regime": regime.as_dict(),
        "universe": {
            "codes": len(frames.bars),
            "tradable": len(scored),
            "excluded": len(frames.bars) - len(scored),
            "on_session": frames.coverage_on(session),
            "min_turnover_idr": S.MIN_TURNOVER_IDR,
            "min_price_idr": S.MIN_PRICE_IDR,
            "frozen_max_fraction": S.MAX_FROZEN_FRACTION,
        },
        "thresholds": {
            "rs": spec.rs_min,
            "breadth": spec.breadth,
            "cap_breadth": M.BREADTH_CAPITULATION,
            "quiet_quantile": 0.40,
            "max_breakout_pct": S.MAX_BREAKOUT_PCT,
        },
        "index_context": context,
        "screens": screens,
        "rows": rows,
    }


def _horizon(as_of: date) -> str:
    day = as_of.strftime("%a")
    if day == "Fri":
        return "next week"
    return "tomorrow"


def plan(as_of: date | None = None, exit_method: str | None = None) -> Plan:
    """The plan for the next session.

    `as_of` defaults to the last session with data — tonight's close, or
    Friday's close if you are reading this on the weekend. The horizon follows
    from it.
    """
    source, label = _active
    evidence = M.default_evidence()
    spec = M.family_spec(evidence.family)
    exit_name = exit_method or evidence.exit_method or M.DEFAULT_EXIT

    try:
        frames = _load(source, label)
    except Exception as exc:
        log.warning("plan: could not load bars from %s: %s", label, exc)
        raise

    session = frames.as_of()
    if session is None or pd.isna(session):
        raise RuntimeError(f"no benchmark bars available from {label}")
    session = cast(pd.Timestamp, session)
    replayed = False
    if as_of is not None and pd.Timestamp(as_of) < session:
        session = cast(pd.Timestamp, pd.Timestamp(as_of))
        replayed = True

    key = (label, session.date().isoformat(), exit_name, spec.family)
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit

    regime, candidates, watchlist, ranked = S.screen(frames, session, exit_name, spec)
    # The band's measured 5-session drift travels with the regime, so the
    # verdict's stand-down case can show a number rather than an instruction.
    regime = dataclasses.replace(regime, measured_drift=R.band_drift(regime.band))
    # In the capitulation band the plan watches the tier-3 rule (docs/25): the
    # only non-trending rule the study measured anywhere near the bar - and the
    # one it refused on quarterly windows and survivorship. Never a ticket.
    cap_watch = (
        S.cap_watch(frames, session, regime.breadth) if regime.band == "capitulation" else ()
    )
    as_of_date = session.date()
    calendar = frames.sessions()
    market_open = regime.breadth_open and (regime.index_above_200 or not spec.need_bench)

    required = tuple(r.key for r in M.RULES if _rule_required(r.key, spec))
    next_session = S.next_session(as_of_date, calendar)
    next_basis = S.next_session_basis(as_of_date, calendar)
    # The verdict is built from the same numbers the plan shows, and it is the
    # single source for the headline: two sentences describing one session is how
    # a UI ends up disagreeing with itself.
    verdict = V.build(
        regime=regime,
        candidates=candidates,
        watchlist=watchlist,
        required_gates=required,
        evidence=evidence,
        bars_session=as_of_date,
        # For a replay the anchor is the session being replayed, so the
        # exchange calendar read is the last session at or before it - otherwise
        # every ?as_of= replay would fail the bars-current check by construction.
        exchange_session=(next((d.date() for d in reversed(calendar) if d <= session), None)),
        # The wall clock's own anchor: the benchmark's calendar cannot judge the
        # benchmark, because a stale frame always compares equal to itself
        # (docs/accuracy-2026-11-14.md #8). A replay is old by design and passes
        # None, so the staleness leg of bars_current stays off for it.
        expected_session=None if replayed else expected_last_session(),
        universe_size=regime.universe_size,
        names_on_session=frames.coverage_on(session),
        phantom_dropped=frames.phantom_dropped,
        next_session=next_session,
        next_session_basis=next_basis,
        frequency=M.regime_frequency(),
    )
    washout_case = None
    if regime.band == "capitulation":
        washout_case = W.case(
            frames,
            session,
            regime.breadth,
            watchlist=tuple(watchlist),
            withheld=bool(verdict.state == "DATA_UNSAFE"),
        )
    result = Plan(
        as_of=as_of_date,
        session_label=as_of_date.strftime("%a %d %b %Y"),
        next_session=next_session,
        next_session_basis=next_basis,
        horizon=_horizon(as_of_date),
        method_name=evidence.family,
        open=market_open,
        headline=verdict.headline,
        regime=regime,
        candidates=tuple(candidates),
        watchlist=tuple(watchlist),
        evidence=evidence,
        ladder=M.ladder(),
        costs={
            "fee_buy": M.FEE_BUY * 100,
            "fee_sell": M.FEE_SELL * 100,
            "slippage": M.SLIPPAGE * 100,
            "round_trip": M.ROUND_TRIP_COST * 100,
            "lot_size": M.LOT_SIZE,
            "risk_budget_idr": M.RISK_BUDGET_IDR,
        },
        source=frames.source,
        ranked=tuple(ranked),
        required_gates=required,
        verdict=verdict.as_dict(),
        coverage={
            "codes": len(frames.bars),
            "benchmark": str(session.date()),
            "tradable_on_session": len(candidates) + len(watchlist),
            # Rows the app refused to screen on, per scripts/repair_phantom_bars.
            # Normally zero after the study's repair; non-zero means a re-fetch
            # reintroduced sessions the exchange never held.
            "phantom_bars_dropped": frames.phantom_dropped,
            "phantom_dates": list(frames.phantom_dates),
            "exchange_sessions": len(calendar),
            # What the verdict's integrity checks read: how many names have a bar
            # on the session, and the floor they have to clear.
            "names_on_session": frames.coverage_on(session),
            "coverage_floor": COVERAGE_FLOOR,
            # How the bars were assembled, so a screen run on a merged pull says
            # so rather than looking identical to one run on the study's cache.
            "bars_basis": frames.source,
            "live_appended": frames.live_appended,
            "partial_bars_rejected": frames.partial_bars_rejected,
            "reason_seconds": next(
                (c.reason.seconds for c in candidates if c.reason is not None),
                None,
            ),
        },
        # Attached to every plan, not only the Method page. A user deciding what
        # to buy tomorrow is owed the searched maximum *and* what survived
        # unseen data in the same glance; separating them is how the headline
        # becomes a promise it never was.
        holdout=M.holdout(),
        frequency=M.regime_frequency(),
        # The same chain's corrected numbers, beside the searched row rather than
        # instead of it. One is what the search found; the other is what the study
        # publishes after its own correctness pass, and telling them apart is the
        # whole reason this app carries both.
        corrected=M.corrected_evidence(),
        idx=_idx_block(),
        five_year=M.five_year_replay(),
        capitulation_watch=cap_watch,
        # The watch and its refusals travel together: a panel that showed the
        # names without the sweep's HIT flags and the quarterly stress would be
        # presenting a lead as a result, which is the one thing this app must not
        # do with this rule.
        capitulation_evidence=(R.capitulation_evidence() if cap_watch else None),
        washout=washout_case,
    )
    with _lock:
        _cache[key] = result
    return result


def warm() -> None:
    """Load the frames and the two persisted payloads for the first reader.

    The startup thread calls this: a cache read is cheap, and a cache miss is
    then paid by the daemon rather than by the first page. The frames load is
    the part that makes a deep-dive request slow on a cold process.
    """
    source, label = _active
    # The plan payload is the hottest request; serve a persisted one first.
    plan_payload()
    frames = _load(source, label)
    session = frames.as_of()
    # The Ideas board and the scanner's "confirmed" filter quote a measured
    # win-rate lift. Build it before the scanner payload so the cached rows
    # carry the evidence rather than a null.
    from .detection import build_report, load_report

    report = load_report()
    if session is not None and report.get("bars_session") != session.date().isoformat():
        build_report(frames)
    scan_payload()
    # The deep-dive run-up replays twelve universes; warm that panel too so the
    # first name page does not pay for it.
    if session is not None:
        S.panel_history(
            frames.source, frames.bars, frames.sessions(), session, features=frames.features
        )


def detail(ticker: str) -> dict[str, object]:
    """One name at the current session, with each gate's measured value.

    Returns the gates whether or not the name passed, because "why not" is the
    question a user asks most often. The plan is read from its persisted
    payload rather than recomputed: the page already fetched it, and a detail
    request should not pay for a universe pass.
    """
    payload = plan_payload()
    code = ticker.upper().strip()
    evidence = payload.get("evidence")
    if not isinstance(evidence, dict):
        evidence = M.default_evidence().as_dict()
    family = str(evidence.get("family") or M.DEFAULT_FAMILY)
    exit_method = str(evidence.get("exit_method") or M.DEFAULT_EXIT)
    spec = M.family_spec(family)
    source, label = _active
    frames = _load(source, label)
    session = frames.as_of()

    # Evaluate against the whole universe's panels regardless of whether the
    # name is in tonight's list: a name that is not in the plan still deserves a
    # full answer, and the panels cannot be built from one ticker.
    record = None
    regime = None
    if session is not None:
        record, regime = S.evaluate_one(frames, session, code, spec)

    gates: tuple[Gate, ...] = ()
    close: float | None = None
    rs = 0.0
    breadth = 0.0
    breakout_level: float | None = None
    if record is not None:
        gates = tuple(record["gates"].values())  # type: ignore[union-attr]
        close = float(record["close"])  # type: ignore[arg-type]
        rs = float(record["rs_rating"])  # type: ignore[arg-type]
        breakout_level = float(record["high_n"])  # type: ignore[arg-type]
        if regime is not None:
            breadth = regime.breadth

    watch = next(
        (w for w in payload.get("watchlist") or [] if isinstance(w, dict) and w.get("ticker") == code),
        None,
    )
    in_plan = close is not None and all(g.passed for g in gates)

    # The run-up, for the Name page: "why not" and "why now" are the same
    # question asked about two different names.
    reason = None
    if session is not None:
        try:
            found = S.reason_for(frames, session, code, spec, exit_method)
            if found is not None:
                reason, histories = found
                # The same gates the plan shows, now with their run lengths.
                gates = S.attach_histories(gates, histories)
        except Exception as exc:  # noqa: BLE001 - a missing history must not 500
            log.warning("plan: no reason for %s: %s", code, exc)

    turnover = (
        float(record["turnover_idr"])  # type: ignore[arg-type]
        if record is not None and record.get("turnover_idr") is not None
        else None
    )
    return {
        "ticker": code,
        "in_plan": in_plan,
        "as_of": payload.get("as_of"),
        "close": close,
        "rs_rating": rs,
        "breadth": breadth,
        "breakout_level": breakout_level,
        "turnover_idr": turnover,
        "blocked_by": watch.get("blocked_by") if watch else None,
        "distance_text": (
            str(watch.get("distance_text")) if watch else "Not close to firing yet."
        ),
        "gates": [g.as_dict() for g in gates],
        "geometry": (
            S._geometry(close, exit_method, turnover_idr=turnover).as_dict()
            if close
            else None
        ),
        "evidence": evidence,
        "reason": reason.as_dict() if reason else None,
    }


def method_card() -> dict[str, object]:
    """The rule chain and its measured proof, for the Method page."""
    evidence = M.default_evidence()
    spec = M.family_spec(evidence.family)
    ladder = M.ladder()
    holdout = M.holdout()
    frequency = M.regime_frequency()
    return {
        "family": evidence.family or M.DEFAULT_FAMILY,
        "exit_method": evidence.exit_method or M.DEFAULT_EXIT,
        "exit_geometry": dict(
            zip(
                ("target_pct", "stop_pct", "hold_bars"),
                M.exit_for(evidence.exit_method or M.DEFAULT_EXIT),
            )
        ),
        "family_summary": spec.label(),
        "rules": [
            {
                "key": r.key,
                "label": r.label,
                "source": r.source,
                "explain": r.explain,
                "required": _rule_required(r.key, spec),
            }
            for r in M.RULES
        ],
        "evidence": evidence.as_dict(),
        # Three tiers, never blended. `citations` carries the file, line and
        # sentence behind every figure that is cited rather than read.
        "corrected": M.corrected_evidence().as_dict(),
        # The same headline with an explicit tick/spread term charged against it.
        # Shown beside the corrected figure rather than replacing it: the study's
        # number stays the study's, and this says what the IDX grid does to it.
        "recost": M.recost_headline().as_dict(),
        # The Wilson interval counts every trade as an independent draw. Tier 1's
        # record sits inside a single gate-open run, so the block interval that
        # resamples whole runs travels beside it rather than replacing it.
        "episode_ci": M.episode_ci().as_dict(),
        "citations": [c.as_dict() for c in C.all_citations()],
        "evidence_tiers": {
            "searched": evidence.as_dict(),
            "corrected": M.corrected_evidence().as_dict(),
            "replay": M.five_year_replay(),
        },
        "corrected_block": C.corrected_tier1(),
        # What was measured at each holding period, and what was refused.
        "horizons": list(M.horizons()),
        "ladder": [e.as_dict() for e in ladder[:12]],
        "families": [
            {
                "family": name,
                "summary": s.label(),
                "breadth": s.breadth,
                "oos_trades": next((e.oos_trades for e in ladder if e.family == name), None),
                "win_rate": next((e.win_rate for e in ladder if e.family == name), None),
                "avg_ret_pct": next((e.avg_ret_pct for e in ladder if e.family == name), None),
                "fold_worst_win_rate": next(
                    (e.fold_worst_win_rate for e in ladder if e.family == name), None
                ),
            }
            for name, s in M.FAMILY_SPECS.items()
        ],
        "bar": {
            "win_rate": M.TARGET_WIN_RATE,
            "avg_trade_pct": M.TARGET_AVG_TRADE_PCT,
            "min_trades": M.MIN_TEST_TRADES,
        },
        "deployment": M.deployment(),
        "robustness": M.robustness(),
        # The three things that answer "should I believe the headline?".
        "holdout": holdout.as_dict() if holdout else None,
        "shipped": M.shipped_config(),
        "five_year": M.five_year_replay(),
        "regime_bands": {
            "trending": M.BREADTH_TRENDING,
            "capitulation": M.BREADTH_CAPITULATION,
            "frequency": frequency.as_dict() if frequency else None,
            "note": (
                "Above the trending line the screen trades; between the two lines "
                "it stays flat, because the study measured that band drifting "
                "about zero over five sessions while a round trip costs 0.50%; "
                "below the capitulation line it watches."
            ),
        },
        "tradability": {
            "min_price_idr": S.MIN_PRICE_IDR,
            "max_frozen_fraction": S.MAX_FROZEN_FRACTION,
            "why": (
                "An audit found 7.0% of the study's trades came from names whose "
                "close does not move - one ticker alone supplied 4.2%. Excluding "
                "them moved the study's own headline down, so the screen applies "
                "the same filter before scoring anything."
            ),
        },
        "costs": {
            "round_trip_pct": M.ROUND_TRIP_COST * 100,
            "note": "Fees and slippage are inside every measured trade.",
            "idx_note": (
                "This is the study's flat model and it carries no spread term. The "
                "ticket prices the real one separately, and `recost` charges the "
                "tick grid back onto the headline itself."
            ),
            "recost_assumption": M.recost_headline().assumption,
            "episode_ci_note": M.episode_ci().note,
        },
        "idx": _idx_block(),
        "regimes": R.card(),
        "capitulation": R.capitulation_evidence(),
        "studies_at": M.DOCS_DIR.name,
    }


def start_refresh(wait: bool = False) -> dict[str, object]:
    """Pull the latest bars and re-run the analysis (see `refresh.py`)."""
    from . import refresh as R

    return R.start(wait=wait).as_dict()


def refresh_status(job_id: str) -> dict[str, object] | None:
    """One refresh job's report, or None when that id is not one of ours."""
    from . import refresh as R

    found = R.report(job_id)
    return found.as_dict() if found else None


def cancel_refresh(job_id: str) -> bool:
    """Ask a running refresh to stop between names."""
    from . import refresh as R

    return R.cancel(job_id)


def _idx_block() -> dict[str, object]:
    """The IDX tables the UI renders, so no component hard-codes a tick size."""
    return X.tables()


def size_ticket(
    price: float,
    median_turnover_60: float | None = None,
    risk_budget_idr: float | None = None,
    exit_method: str | None = None,
    spread_ticks: int = 2,
) -> dict[str, object]:
    """Size one order without running a universe pass (docs/21 §8)."""
    return S.size_ticket(price, median_turnover_60, risk_budget_idr, exit_method, spread_ticks)


def idx_tables() -> dict[str, object]:
    """The tick, AR and fee tables, for a UI that will not hard-code them."""
    return _idx_block()


def _rule_required(key: str, spec: M.FamilySpec) -> bool:
    """Whether the running family actually applies this rule.

    A family that does not read the index still has to show the index reading -
    but labelled as not one of its conditions, rather than as a failed gate the
    user thinks they can fix.
    """
    return {
        "index_above_200": spec.need_bench,
        "breadth": True,
        "relative_strength": True,
        "quiet_vol": True,
        "weekly_trend": spec.need_weekly,
        "breakout": True,
    }.get(key, True)


def ladder() -> tuple[Evidence, ...]:
    """Every measured row clearing both bars, best average return first."""
    return M.ladder()


__all__ = [
    "Candidate",
    "Evidence",
    "Gate",
    "Plan",
    "Regime",
    "WatchItem",
    "cancel_refresh",
    "detail",
    "idx_tables",
    "invalidate",
    "ladder",
    "method_card",
    "plan",
    "refresh_status",
    "set_source",
    "size_ticket",
    "start_refresh",
]
