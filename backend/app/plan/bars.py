"""Where daily bars come from. This is the seam.

Two adapters satisfy it, which is what makes it a real seam rather than
indirection:

  * `StudyBars`  - the study's own `data/raw/*.csv` and its manifest. This is
                   what the proof was measured on, so it is what the
                   conformance test and any audit use.
  * `LiveBars`   - yfinance through the existing `app.market.fetch_histories`
                   batch, so a screen run tonight uses tonight's bars.

Both return the same thing: a `Frames` object holding one OHLCV frame per code
plus the benchmark, sorted ascending by date, with no NaN closes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Protocol, cast

import pandas as pd

from app.config import CACHE_DIR

from .method import DOCS_DIR

log = logging.getLogger(__name__)

# Jakarta is UTC+7 with no daylight saving, so a fixed offset is exact.
WIB = timezone(timedelta(hours=7))
# The closing match runs 16:00-16:01:59 and post-trading ends 16:15; a daily bar
# belongs to a finished session only after that. 16:02 is the first honest moment.
SESSION_FINAL_AFTER = dtime(16, 2)


def session_is_final(bar_date: date, now: datetime | None = None) -> bool:
    """Whether a bar for `bar_date` belongs to a finished session.

    A daily bar for today is a live, unfinished candle until matching is over.
    Screening it would mean screening a partial price - the classic way a screen
    fires at 10am and is gone by the close - so every path that ingests live bars
    asks this first.
    """
    moment = (now or datetime.now(WIB)).astimezone(WIB)
    if bar_date < moment.date():
        return True
    if bar_date > moment.date():
        return False
    return moment.time() >= SESSION_FINAL_AFTER


# How many calendar days the bars' last session may lag the wall clock's last
# completed session before the app stops trusting the tape. The budget absorbs a
# long weekend and the common single holiday; a full Eid week can overrun it,
# which fails closed - the app says the tape is old rather than screening on it
# in silence. `app/feed.py` uses the same budget for the alert's own stale flag.
DATA_STALE_AFTER_DAYS = 4


def expected_last_session(now: datetime | None = None) -> date:
    """The most recent weekday session the exchange should have finished.

    This is the wall clock's answer to "what session should the bars end on".
    The benchmark's own calendar cannot answer it: a stale benchmark is the thing
    being checked, so a freshness test read from it compares equal every time
    (docs/accuracy-2026-11-14.md #8). A weekday is an expectation, not a fact -
    a holiday means the exchange held nothing - and `DATA_STALE_AFTER_DAYS` is
    the budget that absorbs one.
    """
    moment = (now or datetime.now(WIB)).astimezone(WIB)
    expected = moment.date()
    if moment.time() < SESSION_FINAL_AFTER:
        expected -= timedelta(days=1)
    while expected.weekday() >= 5:
        expected -= timedelta(days=1)
    return expected


BENCHMARK = "^JKSE"
OHLCV = ["date", "open", "high", "low", "close", "volume"]
MIN_BARS = 250  # the study drops anything shorter before building features
# A session needs this share of a normal session's names before the plan will be
# anchored on it.
COVERAGE_FLOOR = 0.60


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _drop_phantom(
    frame: pd.DataFrame, bench: pd.DataFrame | None
) -> tuple[pd.DataFrame, int, set[pd.Timestamp]]:
    """Remove sessions the exchange never held. Returns (frame, count, dates).

    The study found 4,125 (ticker, date) rows on nine dates absent from the ^JKSE
    calendar - volume 0, close carried forward - four of which appeared in *every*
    one of 886 files. Those were pipeline artefacts of days the exchange was shut,
    including a public holiday, and all nine fell inside fold f5: a scored
    out-of-sample fold. A fabricated bar distorts exactly the three things this
    screen computes from price history: the 40-session high, the 200-day
    average behind breadth, and the holding cap.

    The cache has been repaired once already, but the failure is in the fetcher,
    so a re-fetch reintroduces them silently. Rather than trust that, the app
    re-checks on every load and reports how many rows it refused.

    Both conditions are required before a row is dropped - off-calendar *and*
    no volume - so a real trading day missing from a stale benchmark survives.
    """
    if bench is None or bench.empty or frame.empty:
        return frame, 0, set()

    calendar = {cast(pd.Timestamp, pd.Timestamp(d)).normalize() for d in bench["date"]}
    dates = frame["date"].map(lambda d: cast(pd.Timestamp, pd.Timestamp(d)).normalize())
    off_calendar = ~dates.isin(list(calendar))

    volume = frame["volume"] if "volume" in frame.columns else None
    if volume is None:
        # No volume column: off-calendar alone is not enough evidence to delete
        # history, so keep everything and report nothing.
        return frame, 0, set()
    degenerate = volume <= 0

    bad = off_calendar & degenerate
    if not bool(bad.any()):
        return frame, 0, set()

    dropped_dates = cast(set[pd.Timestamp], set(dates[bad]))
    return cast(pd.DataFrame, frame[~bad].reset_index(drop=True)), int(bad.sum()), dropped_dates


@dataclass
class Frames:
    """Every frame the screen needs, aligned on date."""

    bars: dict[str, pd.DataFrame] = field(default_factory=dict)
    benchmark: pd.DataFrame | None = None
    source: str = "none"
    # Bars dropped because they were sessions the exchange never held. Kept as a
    # count so the caller can say so out loud rather than quietly screening on
    # data it has decided not to trust.
    phantom_dropped: int = 0
    phantom_dates: tuple[str, ...] = ()
    # Live bars appended after the study's own last session, and live bars refused
    # because their session had not finished. Both are reported: a merge that
    # silently dropped rows would move breadth without saying so.
    live_appended: int = 0
    partial_bars_rejected: int = 0
    # Precomputed causal columns (app.plan.features). Attached on load or built
    # lazily by the screen; None means "compute the old windowed way".
    features: Any = None
    _as_of_done: bool = field(default=False, repr=False, compare=False)
    _as_of_value: pd.Timestamp | None = field(default=None, repr=False, compare=False)
    _coverage_cache: dict[int, dict[pd.Timestamp, int]] = field(
        default_factory=dict, repr=False, compare=False
    )

    @property
    def codes(self) -> list[str]:
        return sorted(self.bars)

    def sessions(self) -> list[pd.Timestamp]:
        """The exchange calendar, from the benchmark.

        This is the same series the study used to detect phantom bars
        (`scripts/repair_phantom_bars.py`): a date on which ^JKSE has no bar is a
        date IDX did not trade, whatever any single ticker's cache claims.
        """
        if self.benchmark is None or self.benchmark.empty:
            return []
        return [cast(pd.Timestamp, pd.Timestamp(d)) for d in self.benchmark["date"]]

    def as_of(self) -> pd.Timestamp | None:
        """The most recent session the data is actually complete for.

        Anchoring on the newest bar is wrong: a fetch in progress leaves a
        handful of tickers stamped with today while the rest of the universe
        stops at yesterday. Breadth and relative strength are cross-sectional, so
        a session holding 3 names out of 887 does not say the market is 67%
        strong - it says the download is unfinished. The anchor is therefore the
        last session covered by at least `COVERAGE_FLOOR` of the universe.
        """
        if self._as_of_done:
            return self._as_of_value
        last = self.last_session()
        if last is None:
            return None
        counts = self.coverage()
        if not counts:
            self._as_of_done = True
            self._as_of_value = last
            return last
        typical = float(_median(list(counts.values())))
        floor = typical * COVERAGE_FLOOR
        for session in sorted(counts, reverse=True):
            if counts[session] >= floor:
                self._as_of_done = True
                self._as_of_value = session
                return session
        self._as_of_done = True
        self._as_of_value = last
        return last

    def last_session(self) -> pd.Timestamp | None:
        """The newest session any frame has a bar for, however thin."""
        last: pd.Timestamp | None = None
        frames: list[pd.DataFrame] = list(self.bars.values())
        if self.benchmark is not None and not self.benchmark.empty:
            frames.append(self.benchmark)
        for frame in frames:
            if frame.empty:
                continue
            stamp = cast(pd.Timestamp, pd.Timestamp(frame["date"].iloc[-1]))
            if last is None or stamp > last:
                last = stamp
        return last

    def coverage(self, sessions: int = 90) -> dict[pd.Timestamp, int]:
        """How many names have a bar on each of the last `sessions` sessions."""
        cached = self._coverage_cache.get(sessions)
        if cached is not None:
            return cached
        counts: dict[pd.Timestamp, int] = {}
        for frame in self.bars.values():
            if frame.empty:
                continue
            for stamp in pd.to_datetime(frame["date"]).tail(sessions):
                counts[stamp] = counts.get(stamp, 0) + 1
        self._coverage_cache[sessions] = counts
        return counts

    def coverage_on(self, session: pd.Timestamp) -> int:
        """How many names have a bar on exactly this session.

        The last-bar check would read 0 for every replayed session (a frame's
        final bar is the archive's end, not the session being replayed), so the
        count is a presence scan over the session's own date.
        """
        return sum(
            1
            for frame in self.bars.values()
            if not frame.empty and bool((frame["date"] == session).any())
        )

    def __len__(self) -> int:
        return len(self.bars)


def _clean(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """The study's own loading rule (src/universe.py:43-49)."""
    if df is None or df.empty:
        return None
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"])
    out = (
        out.dropna(subset=["close"])
        .drop_duplicates("date")
        .sort_values("date")
        .reset_index(drop=True)
    )
    return out if len(out) else None


def _last_final_date(frame: pd.DataFrame | None, now: datetime | None = None) -> date | None:
    """The newest completed session in a frame, as a date."""
    if frame is None or frame.empty:
        return None
    try:
        stamps = pd.to_datetime(frame["date"])
    except (KeyError, TypeError, ValueError):
        return None
    final = [
        cast(pd.Timestamp, s).date()
        for s in stamps
        if session_is_final(cast(pd.Timestamp, s).date(), now)
    ]
    return max(final) if final else None


class BarsSource(Protocol):
    """The seam: given a universe, return its daily bars."""

    def load(self, codes: list[str] | None) -> Frames: ...


class StudyBars:
    """The study's cached CSVs, read through its manifest.

    `codes=None` means every code in the manifest. The manifest is also the
    provenance: it carries the per-file sha256 the study verified.
    """

    cacheable = True

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root else DOCS_DIR
        self.manifest_path = self.root / "data" / "meta" / "manifest.json"

    def _manifest(self) -> dict:
        """The manifest, read as the provenance it is.

        Failing closed is the point: swallowing an unreadable manifest would
        fall through to unverified live bars, which is a worse screen, not a
        safer one. The error names the file so the fix is one glance.
        """
        try:
            with self.manifest_path.open(encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"unreadable study manifest ({exc.__class__.__name__}): {self.manifest_path}"
            ) from exc

    def _read(self, entries: dict[str, dict], code: str) -> pd.DataFrame | None:
        """One CSV, resolved against the study root.

        The manifest stores paths relative to the study's own directory, so a
        checkout elsewhere would otherwise resolve them against the process CWD.
        A missing file is skipped rather than fatal: the study records fetch
        failures in the manifest and a screen should survive them.
        """
        entry = entries.get(code)
        if not entry:
            return None
        raw = Path(entry["file"])
        path = raw if raw.is_absolute() else (self.root / raw)
        if not path.exists():
            return None
        try:
            return _clean(pd.read_csv(path, parse_dates=["date"]))
        except (OSError, ValueError, KeyError):
            return None

    def stamp(self) -> str:
        """What the persisted plan is keyed on: the manifest, not the clock."""
        try:
            stat = self.manifest_path.stat()
            generated = self._manifest().get("generated_at", "")
            return f"study:{self.root.resolve()}:{stat.st_mtime_ns}:{generated}"
        except (OSError, ValueError, AttributeError):
            return f"study:{self.root}"

    def load(self, codes: list[str] | None = None) -> Frames:
        manifest = self._manifest()
        entries: dict[str, dict] = manifest.get("tickers", {})
        wanted = sorted(codes) if codes else sorted(entries)

        # Read the benchmark first: it *is* the exchange calendar, and the ticker
        # files are validated against it below.
        bench = self._read(entries, BENCHMARK)

        out: dict[str, pd.DataFrame] = {}
        dropped = 0
        phantom: set[pd.Timestamp] = set()
        for code in wanted:
            frame = self._read(entries, code)
            if frame is None:
                continue
            frame, n, bad = _drop_phantom(frame, bench)
            dropped += n
            phantom |= bad
            if len(frame) >= MIN_BARS:
                out[code] = frame

        return Frames(
            bars=out,
            benchmark=bench,
            source=f"study:{self.root}",
            phantom_dropped=dropped,
            phantom_dates=tuple(sorted(d.strftime("%Y-%m-%d") for d in phantom)),
        )


# Store/source codes: no_snapshot (no complete import), no_benchmark (the
# snapshot has no ^JKSE row), store_error (the store raised while choosing the
# default source).
class StoreBars:
    """The normalized SQLite snapshot imported from the study manifest.

    The store is a single file built by `backend/scripts/sync_market.py`.
    Every frame is the study's adjusted OHLCV; the source string carries the
    snapshot id so the plan artifact and the UI can name the exact data.
    """

    cacheable = True

    def __init__(self) -> None:
        from app import market_store

        self.store = market_store

    def stamp(self) -> str:
        return self.store.stamp()

    def load(self, codes: list[str] | None = None) -> Frames:
        snapshot = self.store.latest()
        if not snapshot:
            raise RuntimeError("no complete market snapshot")
        wanted = list(codes) if codes is not None else None
        if wanted is not None and BENCHMARK not in wanted:
            wanted.append(BENCHMARK)
        raw = self.store.read_bars(wanted)
        bench = _clean(raw.pop(BENCHMARK, None))
        if bench is None:
            raise RuntimeError("the market snapshot has no ^JKSE benchmark")
        if wanted is not None and codes is not None:
            raw = {code: frame for code, frame in raw.items() if code in codes}
        out: dict[str, pd.DataFrame] = {}
        dropped = 0
        phantom: set[pd.Timestamp] = set()
        for code, frame in raw.items():
            frame = _clean(frame)
            if frame is None:
                continue
            frame, count, bad = _drop_phantom(frame, bench)
            dropped += count
            phantom |= bad
            if len(frame) >= MIN_BARS:
                out[code] = frame
        source = f"store:{snapshot['id']}:{snapshot.get('generated_at') or ''}"
        return Frames(
            bars=out,
            benchmark=bench,
            source=source,
            phantom_dropped=dropped,
            phantom_dates=tuple(sorted(d.strftime("%Y-%m-%d") for d in phantom)),
        )


class LiveBars:
    """yfinance through the app's batched `fetch_histories`.

    One upstream call per ~100 symbols, not one per ticker: `fetch_histories`
    sends a whole chunk to `yf.download`, so a 887-name pull costs ~9 requests
    instead of 887 throttled single-symbol downloads. That fan-out is the
    refresh button's entire cost.

    The pull is memoized on the requested code set, so the job that pulls the
    universe and then analyses it does not fetch the same names twice.
    """

    cacheable = False

    def __init__(
        self,
        period: str = "5y",
        workers: int = 8,
        force: bool = True,
        on_progress: Callable[[int, int], None] | None = None,
        chunk_size: int = 200,
        chunk_workers: int = 3,
    ) -> None:
        self.period = period
        self.workers = workers
        # True is the refresh's meaning: ask the upstream, do not trust a cache
        # or the weekly store snapshot that the pull is meant to move past.
        self.force = force
        self.on_progress = on_progress
        self.chunk_size = max(1, chunk_size)
        # Chunks overlap: a chunk is one `yf.download` over ~100 names, and the
        # gate already spaces request *starts*, so three in flight hides the
        # upstream latency without tripling the request rate.
        self.chunk_workers = max(1, min(chunk_workers, 8))
        # Codes the pull returned but the MIN_BARS filter dropped, with their
        # last date at pull time: a caller counting failures must not blame a
        # ticker for having a short history, which is not a failed fetch. The
        # frames themselves are the evidence for every other code, so the raw
        # records are not kept - 887 x 1250 of them is a few hundred MB.
        self.short_bars: dict[str, date] = {}
        self._memo: Frames | None = None
        self._memo_key: tuple[tuple[str, ...], str] | None = None

    def stamp(self) -> str:
        # A live screen is only stable within one session date; the cache key
        # deliberately changes at midnight rather than serving yesterday's
        # unfinished bar as today's.
        return f"live:{date.today().isoformat()}"

    def load(self, codes: list[str] | None = None) -> Frames:
        # Live has no universe of its own; a caller that names none gets none.
        key = tuple(sorted({c for c in (codes or []) if c}))
        # The stamp changes at midnight, so a memo cannot outlive the session it
        # was pulled in even when the instance stays the active seam.
        stamp = self.stamp()
        memo_key = (key, stamp)
        if self._memo is not None and self._memo_key == memo_key:
            return self._memo
        if not key:
            # Live has no universe of its own; the caller must name one.
            return Frames(source="live:yfinance")

        from app.market import fetch_histories, latest_cached, normalize_ticker  # late: seam optional

        # The benchmark rides along in the same batch. It is not part of the
        # memo key: a caller asking for the universe gets the calendar with it.
        target = list(key)
        if BENCHMARK not in target:
            target.append(BENCHMARK)

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def pull(chunk: list[str]) -> dict[str, list[dict[str, Any]]]:
            try:
                return fetch_histories(
                    chunk, self.period, "1d", force=self.force, max_workers=self.workers
                )
            except Exception as exc:  # noqa: BLE001 - one chunk must not sink the pull
                log.warning("live batch fetch failed for %d codes: %s", len(chunk), exc)
                return {}

        cached: dict[str, list[dict[str, Any]]] = {}
        pending: list[str] = list(target)
        records: dict[str, list[dict[str, Any]]] = {}
        done = 0
        if self.force:
            # A repeated refresh must not re-pull names already ahead of the
            # weekly store. The live cache written by the previous refresh is
            # the newest source; only names behind the last completed session
            # go upstream. The benchmark is included when it is behind.
            cached = latest_cached(target, self.period, "1d")
            wanted_session = expected_last_session()
            pending = []
            for code in target:
                rows = cached.get(normalize_ticker(code)) or []
                last: date | None = None
                if rows:
                    try:
                        last = date.fromisoformat(str(rows[-1].get("date", ""))[:10])
                    except ValueError:
                        last = None
                if last is None or last < wanted_session:
                    pending.append(code)
                else:
                    records[code] = list(rows)
            done = len(target) - len(pending)
            if self.on_progress is not None and done:
                self.on_progress(min(done, len(key)), len(key))
        chunks = [
            pending[start : start + self.chunk_size]
            for start in range(0, len(pending), self.chunk_size)
        ]
        if chunks:
            with ThreadPoolExecutor(max_workers=min(self.chunk_workers, len(chunks))) as pool:
                futures = {pool.submit(pull, chunk): chunk for chunk in chunks}
                for future in as_completed(futures):
                    chunk = futures[future]
                    pulled = future.result()
                    for code in chunk:
                        sym = normalize_ticker(code)
                        rows = pulled.get(sym)
                        if rows:
                            records[code] = list(rows)
                        elif cached.get(sym):
                            # A failed refresh keeps the last good tail rather
                            # than dropping the name from the merged screen.
                            records[code] = list(cached[sym])
                    done += len(chunk)
                    if self.on_progress is not None:
                        # Reported against the requested universe: the benchmark
                        # is the pull's passenger, not one of the caller's names.
                        self.on_progress(min(done, len(key)), len(key))

        out: dict[str, pd.DataFrame] = {}
        bench: pd.DataFrame | None = None
        short: dict[str, date] = {}
        for code, rows in records.items():
            frame = _clean(pd.DataFrame(rows))
            if code == BENCHMARK:
                bench = frame
                continue
            if frame is None:
                continue
            if len(frame) < MIN_BARS:
                last = _last_final_date(frame)
                if last is not None:
                    short[code] = last
                continue
            out[code] = frame

        self.short_bars = short
        if bench is None:
            log.warning("live benchmark fetch returned no usable bars")
        frames = Frames(bars=out, benchmark=bench, source="live:yfinance")
        self._memo, self._memo_key = frames, memo_key
        return frames


class MergedBars:
    """The study's verified bars with a live tail appended, in memory.

    The study's CSVs stay the base: they carry the manifest's per-file sha256 and
    the phantom-bar repair. Only sessions *after* the study's last one come from
    the live cache, and a bar dated today is used only once today's session is
    over. Nothing is written back to the study - a refresh is not an edit to the
    research.

    The merge is testable without a network: pass a stub for either side.
    """

    def __init__(self, study: BarsSource, live: BarsSource, now: datetime | None = None) -> None:
        self.study = study
        self.live = live
        self.now = now

    def _keep_final(self, frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
        """Drop rows whose session has not finished, counting them."""
        if frame.empty:
            return frame, 0
        stamps = pd.to_datetime(frame["date"])
        mask = stamps.map(lambda d: session_is_final(d.date(), self.now))
        refused = int((~mask).sum())
        return cast(pd.DataFrame, frame[mask.to_numpy()]), refused

    def stamp(self) -> str:
        study = getattr(self.study, "stamp", None)
        live = getattr(self.live, "stamp", None)
        study_stamp = str(study()) if callable(study) else "study"
        live_stamp = str(live()) if callable(live) else "live"
        return f"merged:{study_stamp}+{live_stamp}"

    def load(self, codes: list[str] | None = None) -> Frames:
        base = self.study.load(codes)
        wanted = sorted(codes) if codes else sorted(base.bars)
        live = self.live.load(wanted) if wanted else Frames()

        merged: dict[str, pd.DataFrame] = {}
        appended = 0
        refused_total = 0
        phantom_dropped = base.phantom_dropped
        phantom: set[pd.Timestamp] = {
            cast(pd.Timestamp, pd.Timestamp(d)) for d in base.phantom_dates
        }

        for code in wanted:
            frame = base.bars.get(code)
            if frame is None:
                continue
            live_frame = live.bars.get(code)
            if live_frame is None or live_frame.empty:
                merged[code] = frame
                continue
            tail = cast(pd.DataFrame, live_frame[live_frame["date"] > frame["date"].iloc[-1]])
            if tail.empty:
                merged[code] = frame
                continue
            tail, refused = self._keep_final(tail)
            refused_total += refused
            if tail.empty:
                merged[code] = frame
                continue
            merged[code] = (
                pd.concat([frame, tail], ignore_index=True)
                .drop_duplicates("date")
                .sort_values("date")
                .reset_index(drop=True)
            )
            appended += len(tail)

        # The calendar, extended the same way. It decides which sessions the
        # exchange held, so a stale one would refuse the new bars.
        bench = base.benchmark
        if live.benchmark is not None and not live.benchmark.empty:
            if bench is None or bench.empty:
                bench = live.benchmark
            else:
                bench_tail = cast(
                    pd.DataFrame,
                    live.benchmark[live.benchmark["date"] > bench["date"].iloc[-1]],
                )
                if not bench_tail.empty:
                    bench_tail, _bench_refused = self._keep_final(bench_tail)
                    if not bench_tail.empty:
                        bench = (
                            pd.concat([bench, bench_tail], ignore_index=True)
                            .drop_duplicates("date")
                            .sort_values("date")
                            .reset_index(drop=True)
                        )

        if appended and bench is not None:
            cleaned: dict[str, pd.DataFrame] = {}
            for code, frame in merged.items():
                frame, dropped, bad = _drop_phantom(frame, bench)
                phantom_dropped += dropped
                phantom |= bad
                cleaned[code] = frame
            merged = cleaned

        return Frames(
            bars=merged,
            benchmark=bench,
            source=f"study+live:{appended} bars appended",
            phantom_dropped=phantom_dropped,
            phantom_dates=tuple(sorted(d.strftime("%Y-%m-%d") for d in phantom)),
            live_appended=appended,
            partial_bars_rejected=refused_total,
        )


@lru_cache(maxsize=1)
def default_source() -> BarsSource:
    """Prefer the imported store, then the study's CSVs, then live bars.

    The store is the app's own weekly snapshot; the CSVs remain the source of
    record when the import has not run yet. Live bars are the last resort and
    the only default that reaches Yahoo.
    """
    try:
        from app import market_store

        if market_store.available():
            return StoreBars()
    except Exception as exc:  # noqa: BLE001 - a bad store must not make the app unstartable
        log.warning("market store unusable, falling back: %s", exc)
    study = StudyBars()
    if study.manifest_path.exists():
        return study
    return LiveBars()


# ── the frame cache ──────────────────────────────────────────────────────────
# Reading 886 CSVs takes ~15 seconds; unpickling the cleaned frames takes ~0.1.
# The snapshot is immutable while its stamp holds, so the file is keyed by that
# stamp: a weekly sync produces a new key and the old file is pruned. Live and
# merged sources are not cacheable - their data moves under the stamp.
FRAME_CACHE_VERSION = "4"
_FRAME_DIR = CACHE_DIR / "frames"


def _frame_cache_path(source: BarsSource) -> Path | None:
    expected = getattr(source, "cacheable", False)
    if not expected or os.getenv("PLAN_FRAME_CACHE", "1") in {"0", "false", "False"}:
        return None
    stamp = getattr(source, "stamp", None)
    if not callable(stamp):
        return None
    try:
        raw = f"{FRAME_CACHE_VERSION}|{type(source).__name__}|{stamp()}"
    except Exception as exc:  # noqa: BLE001 - a stamp failure is not fatal
        log.warning("frames: unstampable source %r: %s", type(source).__name__, exc)
        return None
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
    return _FRAME_DIR / f"{digest}.pkl"


def _attach_features(frames: Frames) -> None:
    if frames.features is not None:
        return
    try:
        from .features import Features

        frames.features = Features.build(frames.bars)
    except Exception as exc:  # noqa: BLE001 - fall back to the windowed code
        log.warning("frames: feature build failed, using windowed path: %s", exc)
        frames.features = None


def _prune_frames(keep: int = 2) -> None:
    try:
        files = sorted(_FRAME_DIR.glob("*.pkl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except OSError as exc:  # noqa: BLE001 - pruning must not break a load
        log.debug("frames: prune failed: %s", exc)


def load_frames(source: BarsSource) -> Frames:
    """Load a source's frames, preferring the pickled snapshot when it is valid."""
    path = _frame_cache_path(source)
    if path is not None and path.exists():
        try:
            with path.open("rb") as fh:
                cached = pickle.load(fh)
            if isinstance(cached, Frames):
                if cached.features is None:
                    _attach_features(cached)
                if not cached._as_of_done:
                    cached.as_of()
                    cached.coverage()
                _save_frames(path, cached)
                log.info("frames: cache hit %s", path.name)
                return cached
        except Exception as exc:  # noqa: BLE001 - a corrupt cache is just a miss
            log.warning("frames: unreadable cache %s, rebuilding: %s", path.name, exc)

    started = time.perf_counter()
    frames = source.load(None)
    _attach_features(frames)
    # Pay the coverage scan once, at build time: the session anchor and its
    # coverage map are part of the snapshot, and a loaded cache should not
    # repeat a two-second pass before its first answer.
    try:
        frames.as_of()
        frames.coverage()
    except Exception as exc:  # noqa: BLE001 - a cache without the anchor still loads
        log.debug("frames: anchor unavailable: %s", exc)
    if path is not None:
        _save_frames(path, frames)
        elapsed = time.perf_counter() - started
        log.info("frames: built %s in %.2fs", path.name, elapsed)
    return frames


def _save_frames(path: Path, frames: Frames) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(frames, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
        _prune_frames()
    except (OSError, pickle.PickleError) as exc:  # noqa: BLE001 - cache is optional
        log.warning("frames: write failed: %s", exc)
