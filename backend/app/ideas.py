"""Trade ideas: the plan's names, why they fired, and every measured detail.

The page answers three questions in order:

    what      the idea: entry, stop, target, reward/risk, current status
    why       the gates that passed, when each turned true, and the run-up
    details   geometry, costs, AR bands, quality confirmations, paper book

The list is the plan's own candidates plus its watchlist, with the paper book's
open and closed trades folded in. Nothing here is a second signal engine: a
"ready" idea is exactly a candidate the measured chain cleared tonight.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import pandas as pd

from app import paper

from .plan import detection
from .plan import method as M
from .plan import screen as S
from . import plan as planner

log = logging.getLogger(__name__)

# The confirmation set selected by the measured report. `score` still shows
# all five checks, including the volume check that did not help.
CONFIRMED_KEYS = detection.CONFIRMED_KEYS


def _measured() -> dict[str, Any] | None:
    report = detection.load_report()
    variants = report.get("variants") or {}
    base = variants.get("all") or {}
    selected = report.get("selected")
    chosen = variants.get(selected or "") or {}
    if not base:
        return None
    return {
        "selected": selected,
        "baseline_win_rate": base.get("win_rate"),
        "baseline_signals": base.get("signals"),
        "baseline_avg_ret_pct": base.get("avg_ret_pct"),
        "confirmed_win_rate": chosen.get("win_rate"),
        "confirmed_signals": chosen.get("signals"),
        "confirmed_avg_ret_pct": chosen.get("avg_ret_pct"),
        "uplift_win_rate": report.get("uplift_win_rate"),
        "generated_at": report.get("generated_at"),
        "bars_session": report.get("bars_session"),
    }


def _quality(panel: Any, i: int | None, rs_rating: float) -> dict[str, Any] | None:
    if panel is None or i is None:
        return None
    checks = detection.quality_checks(panel, i, rs_rating)
    score = detection.quality_score(checks)
    return {
        "score": score,
        "grade": detection.quality_grade(score),
        "confirmed": all(check.passed for check in checks if check.key in CONFIRMED_KEYS),
        "checks": [check.as_dict() for check in checks],
    }


def _ranked(plan: dict[str, Any], code: str) -> dict[str, Any] | None:
    return next(
        (row for row in plan.get("ranked") or [] if isinstance(row, dict) and row.get("ticker") == code),
        None,
    )


def _candidate_idea(
    cand: dict[str, Any],
    plan: dict[str, Any],
    panel: Any,
    at: int | None,
    quality: dict[str, Any] | None,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    code = str(cand["ticker"])
    geometry = cand.get("geometry") or {}
    reason = cand.get("reason") or {}
    gates = cand.get("gates") or []
    ranked = _ranked(plan, code) or {}
    quality_score = (quality or {}).get("score", 0)
    summary = (
        f"Cleared every condition on {cand.get('as_of')}: "
        f"{float(cand.get('breakout_pct') or 0):+.1f}% through the 40-session high, "
        f"RS {float(cand.get('rs_rating') or 0):.0f}, volatility "
        f"{float(cand.get('vol20') or 0):.1f}% against {float(cand.get('vol20_median') or 0):.1f}%. "
        f"{quality_score}/5 confirmations."
    )
    risks: list[str] = []
    friction = geometry.get("friction") or {}
    over = friction.get("over_study_pct")
    if isinstance(over, (int, float)) and over > 0:
        risks.append(
            f"Round-trip friction is {friction.get('total_pct')}% against the study's "
            f"{friction.get('study_model_pct')}% model ({over:+.2f} pts)."
        )
    atr = float(panel.cap_atr_pct[at]) if panel is not None and at is not None else None
    stop_pct = geometry.get("stop_pct")
    if atr and atr > 0 and stop_pct:
        risks.append(
            f"The {stop_pct:.0f}% stop is {stop_pct / atr:.1f} ATR away "
            f"(ATR {atr:.1f}% of price). A wide stop is wide risk, not a safe one."
        )
    participation = geometry.get("participation_pct")
    if isinstance(participation, (int, float)):
        risks.append(
            f"The rule size is {participation:.2f}% of 60-session turnover; "
            "above 2% the study refuses the name."
        )
    turnover = cand.get("turnover_idr")
    if isinstance(turnover, (int, float)) and turnover < 1_000_000_000:
        risks.append(
            "Median turnover is under Rp1bn a day; a thin book can gap through the stop."
        )
    risks.append(
        "The base rate is a searched study result, not a forecast. Read the caveat below "
        "before sizing."
    )
    position = next(
        (p for p in snapshot.get("open_positions") or [] if p.get("ticker") == code), None
    )
    if position is not None:
        status = "open"
        last = position.get("last_price")
        pnl_pct = position.get("unrealized_pct")
    else:
        status = "ready"
        last = cand.get("close")
        pnl_pct = None
    return {
        "id": f"{code.lower()}-{plan.get('as_of')}",
        "ticker": code,
        "name": cand.get("name"),
        "side": "long",
        "status": status,
        "posted": plan.get("as_of"),
        "session_label": plan.get("session_label"),
        "entry": geometry.get("entry_ref"),
        "stop": geometry.get("stop_price"),
        "target": geometry.get("target_price"),
        "reward_risk": geometry.get("reward_risk"),
        "target_pct": geometry.get("target_pct"),
        "stop_pct": geometry.get("stop_pct"),
        "hold_bars": geometry.get("hold_bars"),
        "conditional": False,
        "last": last,
        "change_pct": cand.get("change_pct"),
        "pnl_pct": pnl_pct,
        "why": {
            "summary": summary,
            "gates": gates,
            "reason": reason,
            "quality": quality,
            "blocked_by": None,
            "distance_text": None,
        },
        "details": {
            "geometry": geometry,
            "evidence": plan.get("evidence"),
            "costs": plan.get("costs"),
            "ar": reason.get("ar"),
            "levels": reason.get("levels"),
            "ranked": ranked,
            "risks": risks,
            "paper": position,
            "source": plan.get("source"),
            "verdict": (plan.get("verdict") or {}).get("state"),
        },
    }


def _watch_idea(
    item: dict[str, Any],
    plan: dict[str, Any],
    panel: Any,
    quality: dict[str, Any] | None,
    at: int | None,
) -> dict[str, Any]:
    code = str(item["ticker"])
    ranked = _ranked(plan, code) or {}
    close = float(item.get("close") or 0)
    blocked_key = str(item.get("blocked_by") or "")
    # Only a breakout has a price trigger. Breadth, RS and volatility are
    # conditions, not levels; showing a fake level for them would be a lie.
    trigger = (
        float(panel.high40[at])
        if blocked_key == "breakout" and panel is not None and at is not None
        else None
    )
    to_trigger = 100.0 * (trigger / close - 1.0) if trigger and close else None
    exit_method = str((plan.get("evidence") or {}).get("exit_method") or M.DEFAULT_EXIT)
    target_pct, stop_pct, hold = M.exit_for(exit_method)
    target = trigger * (1.0 + target_pct / 100.0) if trigger else None
    stop = trigger * (1.0 - stop_pct / 100.0) if trigger else None
    blocked = str(item.get("blocked_by") or "").replace("_", " ")
    summary = (
        f"Blocked by {blocked or 'one condition'}: {item.get('distance_text') or 'not close yet'}."
        + (
            f" If it clears {trigger:,.0f} ({to_trigger:+.1f}%), the method's ticket is "
            f"entry {trigger:,.0f}, stop {stop:,.0f}, target {target:,.0f}."
            if trigger is not None and to_trigger is not None and stop and target
            else " This gate is a condition, not a price level: wait for the reading to change."
            if blocked_key
            else ""
        )
    )
    return {
        "id": f"{code.lower()}-watch-{plan.get('as_of')}",
        "ticker": code,
        "name": item.get("name"),
        "side": "long",
        "status": "waiting",
        "posted": plan.get("as_of"),
        "session_label": plan.get("session_label"),
        "entry": round(trigger, 2) if trigger else None,
        "stop": round(stop, 2) if stop else None,
        "target": round(target, 2) if target else None,
        "reward_risk": round(target_pct / stop_pct, 3) if stop_pct else None,
        "target_pct": target_pct,
        "stop_pct": stop_pct,
        "hold_bars": hold,
        "conditional": True,
        "last": close or None,
        "change_pct": None,
        "pnl_pct": None,
        "why": {
            "summary": summary,
            "gates": [],
            "reason": None,
            "quality": quality,
            "blocked_by": item.get("blocked_by"),
            "distance_text": item.get("distance_text"),
        },
        "details": {
            "geometry": None,
            "evidence": plan.get("evidence"),
            "costs": plan.get("costs"),
            "ar": None,
            "levels": {
                "trigger": round(trigger, 2) if trigger else None,
                "to_trigger_pct": round(to_trigger, 2) if to_trigger is not None else None,
            },
            "ranked": ranked,
            "paper": None,
            "source": plan.get("source"),
            "verdict": (plan.get("verdict") or {}).get("state"),
        },
    }


def _paper_ideas(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    ideas: list[dict[str, Any]] = []
    for pos in snapshot.get("open_positions") or []:
        entry = float(pos.get("entry_price") or 0)
        last = pos.get("last_price")
        ideas.append(
            {
                "id": f"{str(pos.get('ticker')).lower()}-paper-open-{pos.get('entry_date')}",
                "ticker": pos.get("ticker"),
                "name": None,
                "side": "long",
                "status": "open",
                "posted": pos.get("entry_date"),
                "session_label": pos.get("priced_as_of"),
                "entry": entry,
                "stop": pos.get("stop"),
                "target": pos.get("target"),
                "reward_risk": None,
                "target_pct": None,
                "stop_pct": None,
                "hold_bars": pos.get("hold_bars"),
                "last": last,
                "change_pct": None,
                "pnl_pct": pos.get("unrealized_pct"),
                "why": {
                    "summary": (
                        f"Paper position opened {pos.get('entry_date')} at {entry:,.0f}; "
                        f"last {last:,.0f} ({pos.get('unrealized_pct'):+.1f}%)."
                        if last is not None and pos.get("unrealized_pct") is not None
                        else f"Paper position opened {pos.get('entry_date')} at {entry:,.0f}."
                    ),
                    "gates": [],
                    "reason": None,
                    "quality": None,
                    "blocked_by": None,
                    "distance_text": None,
                },
                "details": {"paper": pos, "geometry": None, "ranked": None},
            }
        )
    for trade in snapshot.get("closed_trades") or []:
        entry = float(trade.get("entry_price") or 0)
        exit_price = trade.get("exit_price")
        ideas.append(
            {
                "id": f"{str(trade.get('ticker')).lower()}-paper-closed-{trade.get('exit_date')}",
                "ticker": trade.get("ticker"),
                "name": None,
                "side": "long",
                "status": "closed",
                "posted": trade.get("entry_date"),
                "session_label": trade.get("exit_date"),
                "entry": entry,
                "stop": None,
                "target": None,
                "reward_risk": None,
                "target_pct": None,
                "stop_pct": None,
                "hold_bars": None,
                "last": exit_price,
                "change_pct": None,
                "pnl_pct": trade.get("return_pct"),
                "why": {
                    "summary": (
                        f"Closed {trade.get('exit_date')} at {exit_price:,.0f}: "
                        f"{trade.get('return_pct'):+.1f}% ({trade.get('reason') or 'exit'})."
                    ),
                    "gates": [],
                    "reason": None,
                    "quality": None,
                    "blocked_by": None,
                    "distance_text": None,
                },
                "details": {"paper": trade, "geometry": None, "ranked": None},
            }
        )
    return ideas


def build(
    plan: dict[str, Any],
    frames: Any,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The response the Ideas page reads, from the persisted plan and frames."""
    feat = getattr(frames, "features", None) or S._ensured_features(frames)
    # The board describes the plan's session, which may be a replay (`as_of`)
    # rather than the frames' newest one.
    session = (
        pd.Timestamp(plan["as_of"]) if plan.get("as_of") else frames.as_of()
    )
    paper_book = snapshot if snapshot is not None else {}
    if snapshot is None:
        try:
            paper_book = paper.snapshot()
        except Exception as exc:  # noqa: BLE001 - the book is optional
            log.warning("ideas: paper book unavailable: %s", exc)
            paper_book = {}
    measured = _measured()
    ideas: list[dict[str, Any]] = []
    paper_ideas = _paper_ideas(paper_book) if isinstance(paper_book, dict) else []
    seen: set[str] = {str(idea.get("ticker")) for idea in paper_ideas}

    for item in plan.get("candidates") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("ticker"))
        if code in seen:
            continue
        panel = feat.get(code) if feat is not None else None
        at = panel.index(session) if panel is not None and session is not None else None
        quality = _quality(panel, at, float(item.get("rs_rating") or 0))
        ideas.append(_candidate_idea(item, plan, panel, at, quality, paper_book))
        seen.add(code)

    for item in plan.get("watchlist") or []:
        if not isinstance(item, dict) or str(item.get("ticker")) in seen:
            continue
        code = str(item.get("ticker"))
        panel = feat.get(code) if feat is not None else None
        at = panel.index(session) if panel is not None and session is not None else None
        quality = _quality(panel, at, float(item.get("rs_rating") or 0))
        ideas.append(_watch_idea(item, plan, panel, quality, at))
        seen.add(code)

    ideas.extend(paper_ideas)

    ideas.sort(
        key=lambda idea: (
            {"ready": 0, "open": 1, "waiting": 2, "closed": 3}.get(str(idea.get("status")), 4),
            -(int(((idea.get("why") or {}).get("quality") or {}).get("score") or 0)),
            str(idea.get("ticker")),
        )
    )
    counts = {
        status: sum(1 for idea in ideas if idea.get("status") == status)
        for status in ("ready", "waiting", "open", "closed")
    }
    return {
        "as_of": plan.get("as_of"),
        "session_label": plan.get("session_label"),
        "source": plan.get("source"),
        "verdict": plan.get("verdict"),
        "counts": {**counts, "ideas": len(ideas)},
        "confirmed": sum(
            1 for idea in ideas if ((idea.get("why") or {}).get("quality") or {}).get("confirmed")
        ),
        "detection": measured,
        "stats": paper_book.get("stats") if isinstance(paper_book, dict) else None,
        "ideas": ideas,
    }


def payload(as_of: str | None = None) -> dict[str, Any]:
    source, label = planner._active
    frames = planner._load(source, label)
    when = date.fromisoformat(as_of) if as_of else None
    return build(planner.plan_payload(when), frames)


def detail(ticker: str, as_of: str | None = None) -> dict[str, Any] | None:
    code = ticker.upper().strip()
    found = payload(as_of)
    return next((idea for idea in found["ideas"] if str(idea.get("ticker")) == code), None)
