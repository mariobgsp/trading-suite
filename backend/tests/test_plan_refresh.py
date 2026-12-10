"""The refresh job: what it refuses to screen, and what it reports.

No network and no study here: every pull goes through `refresh._live_source` and
the base bars through `refresh._study_source`, so the whole sequence runs in
milliseconds. The rules pinned are the ones that make the button safe to press —
an unfinished session is never screened, and a partial pull cannot pass silently.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from app import market
from app.plan import bars as B
from app.plan import refresh as R

WIB = R.WIB
SESSION = date(2026, 10, 9)  # a Friday
NEXT = date(2026, 10, 12)  # the Monday after


def at(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=WIB)


def _sessions(end: date, n: int = 260) -> list[date]:
    out: list[date] = []
    day = end
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return sorted(out)


def _frame(dates: list[date], start: float = 1_000.0) -> pd.DataFrame:
    close = [start * (1.0 + 0.0005 * i) for i in range(len(dates))]
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates),
            "open": close,
            "high": [c * 1.01 for c in close],
            "low": [c * 0.99 for c in close],
            "close": close,
            "volume": [2_000_000.0] * len(dates),
        }
    )


def _records(dates: list[date]) -> list[dict[str, object]]:
    return [
        {"date": d.isoformat(), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
        for d in dates
    ]


class StubSource:
    """A BarsSource over frames a test built."""

    def __init__(self, frames: B.Frames) -> None:
        self._frames = frames

    def load(self, codes: list[str] | None = None) -> B.Frames:
        return self._frames


# ── the session clock ───────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("bar", "now", "final"),
    (
        (SESSION, at(2026, 10, 9, 9, 30), False),  # session I, mid-candle
        (SESSION, at(2026, 10, 9, 16, 1), False),  # closing match still running
        (SESSION, at(2026, 10, 9, 16, 2), True),  # post-trading
        (SESSION, at(2026, 10, 10, 7, 0), True),  # the next morning
        (NEXT, at(2026, 10, 9, 16, 2), False),  # a bar dated in the future
    ),
)
def test_a_session_is_only_final_after_the_close(bar: date, now: datetime, final: bool):
    assert R.session_is_final(bar, now) is final


def test_the_last_final_session_ignores_todays_unfinished_bar():
    records = _records([SESSION, NEXT])
    assert R._last_final_session(records, at(2026, 10, 12, 10, 0)) == SESSION
    assert R._last_final_session(records, at(2026, 10, 12, 16, 30)) == NEXT
    assert R._last_final_session([], at(2026, 10, 12, 16, 30)) is None


@pytest.mark.parametrize(
    ("now", "expected"),
    (
        (at(2026, 10, 14, 9, 30), date(2026, 10, 13)),  # mid-session Wed: yesterday
        (at(2026, 10, 14, 16, 2), date(2026, 10, 14)),  # the close just finished: today
        (at(2026, 10, 17, 9, 30), date(2026, 10, 16)),  # Saturday: Friday
        (at(2026, 10, 19, 9, 30), date(2026, 10, 16)),  # Monday morning: still Friday
    ),
)
def test_expected_last_session_tracks_the_wall_clock(now: datetime, expected: date):
    """The freshness anchor: what session should the bars end on, by the clock."""
    assert B.expected_last_session(now) == expected


def test_bar_dates_arrive_in_every_shape_the_cache_uses():
    assert R._bar_date({"date": "2026-10-09T00:00:00"}) == SESSION
    assert R._bar_date({"date": SESSION}) == SESSION
    assert R._bar_date({"date": datetime(2026, 10, 9, 5, 0)}) == SESSION
    assert R._bar_date({}) is None
    assert R._bar_date("nonsense") is None


# ── the merge ───────────────────────────────────────────────────────────────
def test_merged_bars_appends_only_finished_sessions():
    study_dates = _sessions(SESSION)[-8:]
    live_dates = study_dates + [NEXT]
    study = StubSource(
        B.Frames(
            bars={"AAA": _frame(study_dates)},
            benchmark=_frame(study_dates),
            source="study",
        )
    )
    live = StubSource(B.Frames(bars={"AAA": _frame(live_dates)}, benchmark=_frame(live_dates)))
    # 11:00 on the live session: NEXT is today and still trading.
    merged = B.MergedBars(study, live, now=at(2026, 10, 12, 11, 0)).load(None)

    assert len(merged.bars["AAA"]) == len(study_dates), "an unfinished bar was screened"
    assert merged.live_appended == 0
    assert merged.partial_bars_rejected == 1

    # After the close the same pull is accepted.
    closed = B.MergedBars(study, live, now=at(2026, 10, 12, 16, 30)).load(None)
    assert closed.live_appended == 1
    assert closed.partial_bars_rejected == 0
    assert closed.bars["AAA"]["date"].iloc[-1].date() == NEXT
    assert closed.source.startswith("study+live")
    closed_at = closed.as_of()
    assert closed_at is not None and closed_at.date() == NEXT


def test_merged_bars_is_a_no_op_when_the_live_side_is_empty():
    study_dates = _sessions(SESSION)[-8:]
    study = StubSource(
        B.Frames(bars={"AAA": _frame(study_dates)}, benchmark=_frame(study_dates), source="study")
    )
    merged = B.MergedBars(study, StubSource(B.Frames()), now=at(2026, 10, 12, 16, 30)).load(None)
    assert merged.live_appended == 0
    assert len(merged.bars["AAA"]) == len(study_dates)


# ── the live pull ───────────────────────────────────────────────────────────
def _hist_records(dates: list[date], close: float = 1_000.0) -> list[dict[str, object]]:
    return [
        {
            "date": d.isoformat(),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1.0,
        }
        for d in dates
    ]


def test_live_bars_pulls_the_universe_in_one_batched_pass(monkeypatch: pytest.MonkeyPatch):
    """One `fetch_histories` per chunk — not one throttled call per ticker."""
    live_dates = _sessions(NEXT)[-260:]
    calls: list[list[str]] = []
    progress: list[tuple[int, int]] = []

    def fake_histories(tickers, period="1y", interval="1d", force=False, max_workers=8):
        calls.append(list(tickers))
        return {market.normalize_ticker(t): _hist_records(live_dates) for t in tickers}

    monkeypatch.setattr(market, "fetch_histories", fake_histories)
    monkeypatch.setattr(market, "latest_cached", lambda *_a, **_k: {})
    live = B.LiveBars(
        period="5y", chunk_size=2, on_progress=lambda done, total: progress.append((done, total))
    )
    frames = live.load(["AAA", "BBB", "CCC"])

    assert [len(chunk) for chunk in calls] == [2, 2], "the pull was not chunked"
    assert "^JKSE" in calls[-1], "the benchmark did not ride along in the batch"
    assert set(frames.bars) == {"AAA", "BBB", "CCC"}
    assert frames.benchmark is not None and len(frames.benchmark) == len(live_dates)
    assert live.short_bars == {}, "the bounded filter was not applied"
    # Progress is reported against the requested universe, not the benchmark.
    assert progress == [(2, 3), (3, 3)]

    # The analysis asks again for the same universe: a memo hit, no second pass.
    again = live.load(["CCC", "AAA", "BBB"])
    assert again is frames
    assert len(calls) == 2, "the second load went back upstream"


def test_live_bars_skips_names_already_current(monkeypatch: pytest.MonkeyPatch):
    """A repeat refresh pulls only the names behind the last session."""
    live_dates = _sessions(NEXT)[-260:]
    target = live_dates[-1]
    calls: list[list[str]] = []

    def fake_histories(tickers, period="1y", interval="1d", force=False, max_workers=8):
        calls.append(list(tickers))
        return {market.normalize_ticker(t): _hist_records(live_dates) for t in tickers}

    monkeypatch.setattr(market, "fetch_histories", fake_histories)
    monkeypatch.setattr(
        market,
        "latest_cached",
        lambda *_a, **_k: {"AAA.JK": _hist_records(live_dates)},
    )
    monkeypatch.setattr(B, "expected_last_session", lambda now=None: target)
    live = B.LiveBars(period="5y", chunk_size=10)
    frames = live.load(["AAA", "BBB"])

    assert calls and all("AAA.JK" not in chunk for chunk in calls), calls
    assert "^JKSE" in calls[0]
    assert set(frames.bars) == {"AAA", "BBB"}
    assert frames.benchmark is not None


def test_live_bars_without_a_universe_returns_nothing(monkeypatch: pytest.MonkeyPatch):
    def should_not_be_called(*_a, **_k):
        raise AssertionError("live pulled upstream for an empty universe")

    monkeypatch.setattr(market, "fetch_histories", should_not_be_called)
    frames = B.LiveBars().load(None)
    assert frames.bars == {}
    assert frames.benchmark is None


def test_a_short_history_is_not_a_failed_fetch(monkeypatch: pytest.MonkeyPatch):
    """MIN_BARS drops a short frame from the screen; the pull still had bars."""
    short_dates = _sessions(SESSION)[-76:]

    def fake_histories(tickers, period="1y", interval="1d", force=False, max_workers=8):
        return {market.normalize_ticker(t): _hist_records(short_dates) for t in tickers}

    monkeypatch.setattr(market, "fetch_histories", fake_histories)
    live = B.LiveBars(period="1y")
    pulled = live.load(["ETWA"])

    assert pulled.bars == {}, "a 76-bar series must not enter the screen"
    assert live.short_bars == {"ETWA": SESSION}

    had, last = R._pulled_state(live, pulled, "ETWA", at(2026, 10, 12, 16, 30))
    assert had is True
    assert last == SESSION

    had, last = R._pulled_state(live, pulled, "GONE", at(2026, 10, 12, 16, 30))
    assert had is False
    assert last is None


def test_a_source_without_a_short_note_counts_from_its_frames():
    dates = _sessions(SESSION)[-8:]
    pulled = B.Frames(bars={"AAA": _frame(dates)}, benchmark=None)
    had, last = R._pulled_state(object(), pulled, "AAA", at(2026, 10, 12, 16, 30))
    assert had is True
    assert last == dates[-1]
    had, last = R._pulled_state(object(), pulled, "BBB", at(2026, 10, 12, 16, 30))
    assert had is False and last is None


def test_the_benchmark_frame_supplies_the_clock():
    dates = _sessions(SESSION)[-8:] + [NEXT]
    bench = _frame(dates)
    now = at(2026, 10, 12, 10, 0)  # NEXT is today and still trading
    assert R._frame_last_final(bench, now) == SESSION
    assert R._partial_in_frame(bench, now) == 1
    assert R._frame_last_final(bench, at(2026, 10, 12, 16, 30)) == NEXT
    assert R._frame_last_final(None, now) is None
    assert R._partial_in_frame(None, now) == 0


# ── the job ─────────────────────────────────────────────────────────────────
class StubLive:
    """A live pull a test can watch: its loads, its frames, its progress."""

    def __init__(self, frames: B.Frames, short_bars=None, on_progress=None) -> None:
        self._frames = frames
        self.short_bars = dict(short_bars or {})
        self.loads = 0
        self.codes: list[str] = []
        self._on_progress = on_progress
        # Set when a test wants the operator to hit stop mid-pull.
        self.stop_before_progress = False

    def load(self, codes: list[str] | None = None) -> B.Frames:
        self.loads += 1
        self.codes = list(codes or [])
        if self.stop_before_progress:
            R._CANCEL.set()
        if self._on_progress is not None:
            self._on_progress(len(self.codes), len(self.codes))
        return self._frames


def _live_frames(dates: list[date], codes: tuple[str, ...] = ("AAA", "BBB")) -> B.Frames:
    return B.Frames(
        bars={code: _frame(dates) for code in codes},
        benchmark=_frame(dates),
        source="live:yfinance",
    )


@pytest.fixture
def job_world(monkeypatch: pytest.MonkeyPatch):
    """A refresh that runs against synthetic bars and no network."""
    study_dates = _sessions(SESSION)[-260:]
    live_dates = _sessions(NEXT)[-260:]
    study = B.Frames(
        bars={"AAA": _frame(study_dates), "BBB": _frame(study_dates)},
        benchmark=_frame(study_dates),
        source="study",
    )
    built: dict[str, StubLive] = {}

    def live_source(period: str, on_progress=None) -> StubLive:
        live = StubLive(_live_frames(live_dates), on_progress=on_progress)
        built["live"] = live
        return live

    monkeypatch.setattr(R, "_live_source", live_source)
    monkeypatch.setattr(R, "_study_source", lambda: StubSource(study))
    monkeypatch.setattr(R, "_RUNNING", None, raising=False)
    R._JOBS.clear()
    R._CANCEL.clear()
    return {"study": study, "live_dates": live_dates, "study_dates": study_dates, "built": built}


def test_the_job_pulls_the_universe_once_and_analyses_on_it(job_world):
    report = R.start(
        wait=True,
        now=at(2026, 10, 12, 16, 30),
        source_factory=lambda: StubSource(
            B.Frames(
                bars={
                    "AAA": _frame(job_world["live_dates"]),
                    "BBB": _frame(job_world["live_dates"]),
                },
                benchmark=_frame(job_world["live_dates"]),
                source="study+live:2 bars appended",
            )
        ),
    )
    assert report.state == "done", report.error
    assert report.names_total == 2
    assert report.names_checked == 2, "progress never reached the end of the pull"
    assert report.names_fetched == 2
    assert report.names_unchanged == 0
    assert report.names_failed == 0
    assert report.session_after == NEXT.isoformat()
    assert report.bars_basis == "study+live"
    assert report.degraded is False
    # 12 sessions of history are replayed for the candidates, so a plan exists.
    assert report.plan["as_of"] == NEXT.isoformat()
    assert report.plan["verdict_state"] in {"ENTER", "WAIT", "NO_TRADE", "DATA_UNSAFE"}
    # One pull for the whole universe; the stale name was not read a second time.
    assert job_world["built"]["live"].loads == 1
    assert job_world["built"]["live"].codes == ["AAA", "BBB"]


def test_the_analysis_reuses_the_pulled_source(job_world, monkeypatch: pytest.MonkeyPatch):
    """The default factory must hand the analysis the instance that just pulled."""
    seen: dict[str, object] = {}
    analysis = B.Frames(
        bars={code: _frame(job_world["live_dates"]) for code in ("AAA", "BBB")},
        benchmark=_frame(job_world["live_dates"]),
        source="study+live:2 bars appended",
    )

    class SpyMerge:
        def __init__(self, study, live, now=None) -> None:
            seen["live"] = live
            self.live = live

        def load(self, codes=None) -> B.Frames:
            return analysis

        def stamp(self) -> str:
            return "spy"

    monkeypatch.setattr(R, "MergedBars", SpyMerge)
    report = R.start(wait=True, now=at(2026, 10, 12, 16, 30))

    assert report.state == "done", report.error
    assert seen["live"] is job_world["built"]["live"]
    assert job_world["built"]["live"].loads == 1, "the analysis went back upstream"


def test_a_partial_pull_is_counted_and_flagged(job_world, monkeypatch: pytest.MonkeyPatch):
    def live_source(period: str, on_progress=None) -> StubLive:
        # BBB never came back: the pull is missing a name it asked for.
        return StubLive(
            _live_frames(job_world["live_dates"], ("AAA",)), on_progress=on_progress
        )

    monkeypatch.setattr(R, "_live_source", live_source)
    report = R.start(
        wait=True,
        now=at(2026, 10, 12, 16, 30),
        source_factory=lambda: StubSource(job_world["study"]),
    )
    assert report.state == "done"
    assert report.names_fetched == 1
    assert report.names_failed == 1
    assert report.failed_sample == ["BBB"]
    assert report.failure_share == pytest.approx(0.5)
    assert report.degraded is True, "half a universe missing must not look like a clean pull"


def test_a_name_behind_the_target_is_unchanged_not_failed(
    job_world, monkeypatch: pytest.MonkeyPatch
):
    frames = B.Frames(
        bars={
            "AAA": _frame(job_world["live_dates"]),
            "BBB": _frame(job_world["study_dates"]),  # pulled, but no new session
        },
        benchmark=_frame(job_world["live_dates"]),
        source="live:yfinance",
    )

    def live_source(period: str, on_progress=None) -> StubLive:
        return StubLive(frames, on_progress=on_progress)

    monkeypatch.setattr(R, "_live_source", live_source)
    report = R.start(
        wait=True,
        now=at(2026, 10, 12, 16, 30),
        source_factory=lambda: StubSource(job_world["study"]),
    )
    assert report.names_fetched == 1
    assert report.names_unchanged == 1
    assert report.names_failed == 0
    assert report.failed_sample == []
    assert report.degraded is False


def test_a_run_with_no_completed_session_fails_loudly(job_world, monkeypatch: pytest.MonkeyPatch):
    def live_source(period: str, on_progress=None) -> StubLive:
        frames = B.Frames(bars={"AAA": _frame(job_world["live_dates"])}, benchmark=None)
        return StubLive(frames, on_progress=on_progress)

    monkeypatch.setattr(R, "_live_source", live_source)
    report = R.start(wait=True, now=at(2026, 10, 12, 16, 30))
    assert report.state == "failed"
    assert report.error and "completed session" in report.error


def test_a_cancelled_pull_stops_before_the_analysis(job_world, monkeypatch: pytest.MonkeyPatch):
    def live_source(period: str, on_progress=None) -> StubLive:
        live = StubLive(_live_frames(job_world["live_dates"]), on_progress=on_progress)
        live.stop_before_progress = True
        return live

    monkeypatch.setattr(R, "_live_source", live_source)
    try:
        report = R.start(wait=True, now=at(2026, 10, 12, 16, 30))
    finally:
        R._CANCEL.clear()
    assert report.state == "cancelled", report.error
    assert report.plan == {}


def test_the_deadline_stops_the_pull(job_world, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(R, "MAX_SECONDS", -1.0)
    report = R.start(wait=True, now=at(2026, 10, 12, 16, 30))
    assert report.state == "cancelled", report.error


def test_a_second_press_attaches_to_the_running_job(monkeypatch: pytest.MonkeyPatch):
    running = R.RefreshReport(id="abc123", state="running")
    monkeypatch.setattr(R, "_JOBS", {"abc123": running})
    monkeypatch.setattr(R, "_RUNNING", "abc123", raising=False)
    again = R.start(wait=True)
    assert again.id == "abc123"
    assert again.already_running is True


def test_cancel_only_affects_the_running_job(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(R, "_RUNNING", "abc123", raising=False)
    R._CANCEL.clear()
    assert R.cancel("nope") is False
    assert R.cancel("abc123") is True
    assert R._CANCEL.is_set()
    R._CANCEL.clear()


def test_the_report_keeps_the_old_endpoint_keys(job_world):
    """A caller that only knew the previous contract still reads something true."""
    report = R.RefreshReport(id="x", state="done", session_after="2026-10-12")
    report.plan = {"open": True}
    payload = report.as_dict()
    assert payload["refreshed"] is True
    assert payload["as_of"] == "2026-10-12"
    assert payload["open"] is True
