# Trading Suite — the IDX scanner

> One question, answered every session: **which Indonesian stocks are near the
> measured setup, and which are on the watchlist?** A scanner, a FastAPI backend,
> and a rule chain re-transcribed from a walk-forward study — with the study's own
> artifacts as the evidence, and "no trade" as a first-class answer.

```
┌──────────────────────┐  /api/scanner + /api/plan  ┌────────────────────┐   ┌──────────────────────┐
│ static frontend-native│ ──────────────────────────▶ │ FastAPI  :8000     │──▶│ study results (CSV)  │
│ :5173  (no build)    │ ◀────────────────────────── │ app/plan/*         │   │ + daily bars + live  │
└──────────────────────┘   SWR cache                └─────────┬──────────┘   │   tail (yfinance)    │
                                                              │ SQLite WAL   └──────────────────────┘
                                                       ┌──────▼───────┐
                                                       │ cache.db     │
                                                       └──────────────┘
```

## Quick start

```sh
chmod +x ./trading-suite
./trading-suite run      # backend :8000 + frontend :5173
./trading-suite verify   # backend tests + frontend typecheck
./trading-suite stop     # kill both
./trading-suite logs      # tail -f /tmp/trading-suite/*.log
```

The backend needs the study checkout (see [Data](#data)) before the scanner can
answer anything. The first ever run reads ~887 ticker files and builds the
feature frame (~15s); that frame is then pickled by data stamp, so later cold
starts load in ~0.2s and the persisted plan/scanner payload answers from SQLite.

<details>
<summary>Raw commands, if you prefer not to use the runner</summary>

```sh
# backend
backend/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload --app-dir backend

# frontend — static files, no install, no build
cd frontend-native && python3 -m http.server 5173 --bind 127.0.0.1
```

Same-origin in deploy (Caddy proxies `/api`), so no CORS config. On the LAN
dev server (`:5173`) the pages call `http://<host>:8000`, which the backend's
CORS list already allows. If your browser resolves `localhost` to IPv6 while
the backend is IPv4, open `http://127.0.0.1:5173` instead.
</details>

## Stack: Rust edge, Python brain, vanilla pages

One small Rust binary sits in front of the Python API. The pages stay
plain HTML/JS with no build step; Python stays the only place that fetches
data or runs the plan rule chain (so the study-conformance tests keep
diffing the same code); Rust owns everything on the request path that is
expensive only because it is repeated:

```
browser ── :5173 ──▶ trading-core (Rust, 7 MB binary, ~10 MB idle RSS)
                      ├─ serves frontend-native/ same-origin (no CORS hop, no second server)
                      ├─ GET /api/plan, /api/scanner → persisted payload in cache.db
                      │    (computed:stable:* rows Python stamps; scanner freshness merged live)
                      ├─ POST /internal/indicators → indicator kernel (golden-tested vs pandas)
                      └─ everything else ──proxy──▶ Python FastAPI :8000
```

| Piece | Owns |
| --- | --- |
| `core/` (Rust) | Static serving, gzip, the two hot default reads, the indicator bundle kernel |
| `backend/` (Python) | yfinance/IDX fetching, the SQLite SWR cache, the plan rule chain and its caches, every other route |
| `frontend-native/` | Vanilla HTML/JS pages; `api.js` probes same-origin on :5173 and falls back to :8000 |

Measured warm, same session, direct Python :8000 vs Rust :5173: plan
**9.0 ms → 0.5 ms**, scanner **10.9 ms → 0.36 ms**, indicator bundle over
500 bars **6.4 ms (pandas) → 1.2 ms** through the HTTP kernel, scanner wire
size **162 KB → 21 KB** gzipped. The idle Python backend is ~400 MB RSS
(pandas import); the core is ~10 MB.

Every Rust shortcut degrades to the Python path, never to a new error:
a cache miss, an expired stamp, or any query variant (`as_of`, exit method)
proxies to Python, which computes and re-stamps; the indicator route falls
back to pandas when the core is unreachable. `TS_FRONTEND=python
./trading-suite run` restores the old python-server layout entirely.
Payloads are served byte-verbatim from the stored text, so no float is
re-serialised on the hot path; the indicator kernel matches pandas exactly
except for occasional one-unit (0.0001) rounding-boundary flips in long
rolling windows — see the tolerance in `core/tests/indicators_golden.rs`.

Run it: `./trading-suite run` builds the core on first use (cargo from
`~/.cargo/bin`) and starts backend + core together; `stop` kills both.
Manual: `cargo build --release --manifest-path core/Cargo.toml`, then run
the binary with `FRONTEND_DIR`, `CACHE_DB`, and `PYTHON_API` set.

### Linux app

`./trading-suite linux` builds and opens the desktop app in [`linux/`](linux/README.md):
a Qt Quick window (WebEngine shell, Omarchy-style) that loads the desk from
the Rust core. It starts the backend and core when they are not running,
and leaves terminal-started servers alone. Install it into the app launcher
with `cmake --install linux/build --prefix ~/.local` after a build.

## The four tabs

| Tab | Route | The question it answers |
| --- | --- | --- |
| **Scanner** | `/` | Setiap saham tradable di universe studi, di satu tabel. Tiap baris membawa kondisi yang sama dengan plan: breakout 40 sesi, momentum top 10%, volatilitas tenang. Filter `Tier 1`, `setup`, `breakout`, `momentum`, `quiet`, dan `capitulation watch`; hanya Tier 1 yang membawa hasil terukur. Klik satu ticker untuk Deep Dive |
| **Deep Dive** | `/deep/{ticker}` | Layak trade secara fundamental? dan secara teknikal? — two separate counted verdicts: the invest case's fundamental pillar (criteria against written bands, share structure, stake trend) and the method's condition chain (each gate with its value and run lengths, and the priced entry/target/stop when the name is buyable), plus the chart with levels, a 52-week range bar, KI filings, ticker news, and the flow-proxy research rail |
| **Ideas** | `/ideas` | What is actionable, why, and at what levels? Every plan candidate and watchlist name as a card: entry / stop / target, reward-risk, the five confirmation checks, the gate chain with run lengths, the twelve-session run-up, and the measured win-rate lift of confirmed over all signals |
| **Backtest** | `/backtest` | Semua metode pada satu target, diadu dengan indeks: every strategy from `app/backtest.py` (MACD/RSI, Stoch reversal, golden cross, EMA crosses, TSMOM, breakout, pullback, volatility compression) simulated over one window through the same fee + slippage model, an equity-curve chart normalised to 100, stats with CAGR / max drawdown / alpha vs the index / time-in-market and a per-strategy walk-forward flag — with the walk-forward study's own corrected headline, the haircuts, and the five-year replay tiers beside it |

### Hidden routes

The old screens remain reachable by URL but are out of the header:

| Route | The question it answers |
| --- | --- |
| `/plan` | Should I buy anything tonight, and if so what exactly? The verdict, the order ticket for each name, the watchlist, and the measured case for standing down |
| `/paper` | The book the app fills by itself from the plan's signals |
| `/flow` | Bandarmology-style cards for a bounded universe: technicals and a **transparent flow-pressure proxy**. Not the vendor LPM, and never a plan input |
| `/method` | The rule chain, the result, the horizons that were measured and refused, the costs, and every citation |

`/screener` and `/market` redirect to `/`: the scanner replaces both.


The Flow panel is deliberately outside the method. Its score is built from Chaikin
Money Flow plus the current IDX foreign-flow print (and optional Stockbit broker
rows on explicit detail requests). The vendor formula and its data are proprietary;
the UI says "proxy" wherever the line appears, and the accuracy panel reports the
proxy's own forward-return record rather than a parity claim.

The selected name also gets an invest case: a fundamental pillar and a technical
pillar, each a count of criteria against written bands rather than a buy call,
plus shares outstanding, controlling versus public float, the stake trend between
archived ownership snapshots, and the ticker's own IDX KI filings and headlines.
Neither pillar is a plan input; `app.plan` does not import the case.

## The answer it gives

**Regime, in three bands** (breadth = share of the tradable universe above its own
200-session average):

| Band | Action |
| --- | --- |
| ≥ 0.60 | trade |
| 0.25 – 0.60 | **flat, by design** |
| < 0.25 | watchlist only |

The flat band is the finding, not a gap: the study measured it drifting about zero
over five sessions while a round trip costs 0.50%. It is ~72% of sessions.

**Entry**: a 40-session breakout, relative strength in the top 10% of the universe,
and 20-session volatility in its own lowest 40%. **Exit**: +13% target, −35% stop,
95-session cap. **Size**: 2% of median 60-session turnover, clamped to 2M–10M IDR,
rejected above 2% participation.

**One verdict per session**, in strict precedence:

| State | Meaning |
| --- | --- |
| `ENTER` | At least one name cleared every condition *and* can be sized |
| `WAIT` | The tape is right; nothing has cleared the chain yet |
| `NO_TRADE` | The band this method does not trade, or nothing fillable |
| `DATA_UNSAFE` | The bars or the evidence cannot be trusted — **every ticket is withheld** |

`DATA_UNSAFE` beats every signal. A screen that says "buy" on a broken bar source is
worse than one that says nothing, so the integrity checks (exchange calendar, bars
current, universe size, coverage, phantom bars, evidence readable) fail closed
rather than sitting beside a ticket as a warning.

## What it refuses to claim

The app shows three evidence tiers and never blends them:

| Tier | What it is |
| --- | --- |
| `searched_census` | a row of the study's results — a maximum over a search, not an expectation |
| `walk_forward_corrected` | what the study publishes after its own correctness pass (the headline) |
| `replay` | a one-window, mark-to-market projection |

- The headline is the **corrected** result: **76.32% win / +1.85% a trade, 9.4% max
  drawdown**, on 76 trades in three folds. The searched maximum (81.07% / +5.51%)
  is shown as what it is — a maximum — and the app says which it is quoting.
- Published trade counts are pools: the family's 523 trades sum four donchian
  windows, and this screen runs one of them (108 trades). Both numbers travel.
- The haircuts travel with the headline: dropping the best fifth of tickers leaves
  **+0.04%**, and unseen folds read **+0.09%**.
- The five-year replay books **+47.9%** for tier 1 — on 18 of 57 trades, with a
  **68.2%** drawdown — and **−80.5%** pooled. Leverage
  is not modelled anywhere, and the one row that does model it puts 3× at −98.29%.
- **Day trading is refused with arithmetic, not opinion**: an intraday sleeve was
  designed, run over 30 configurations and declined — all negative, ~0.36%
  capturable against a 0.40–0.90% round trip, and no real intraday bars exist for
  the thin names this screen trades. No 1–3 session rule exists in the study at all.

The figures that exist only as prose in the study are cited in
[`backend/app/plan/citations.py`](backend/app/plan/citations.py) with file, line,
sentence and regeneration command, and
[`tests/test_plan_citations.py`](backend/tests/test_plan_citations.py) fails the
build when a cited line changes. The rule chain itself is diffed against the
study's own `strategies.signals()` by
[`tests/test_plan_conformance.py`](backend/tests/test_plan_conformance.py).

## The regime layer

The verdict is cut on three breadth bands, and the rounds that produced those
bands then measured what is tradable inside each one. That work - 1,060 bearish
cells, 820 sideways cells and 1,007 institutional-activity cells, each carried to
unseen folds and then re-measured on quarterly windows and under the survivorship
haircut - is read from the study's own artifacts at request time and shown where
the decision is made:

| Where | What it shows |
| --- | --- |
| Tonight, under the band | the band's measured 5-session drift, aggregated from the study's 262k-session diagnostic (+2.11% capitulation, about 0 sideways, +0.63% trending) |
| Tonight, in the capitulation band | the tier-3 watch: the names the study's `cap_bounce` rule would flag, with the sweep, the clean-universe re-measurement and the quarterly stress that refused it |
| Method, "The three regimes" | the per-regime holdout ledger, the frozen replays and their stress, the tier table, the flow census and the exit census |
| Scanner | the same measured drift, and the capitulation watchers when the band is one |

The study's answer, which the app carries rather than argues with: **nothing in the
bearish, sideways or institutional regimes clears the bar.** 0 of 1,060 bearish and
0 of 820 sideways cells cleared 80%/+5%; the best bearish rule is the long
`washout_donchian` at 71.65% / +3.02% (3 of 6 folds), the best sideways rule is
`range_revert` at 56.35% / +1.24%; every short family loses after costs; gating the
champion on institutional accumulation made it worse (51.06% to 45.52% win); and the
flow indicators were measured to *lag* breadth (best forward AUC 0.915 against
breadth's 0.996). All of it lives in
[`backend/app/plan/regimes.py`](backend/app/plan/regimes.py), read from the artifacts,
and [`tests/test_plan_regimes.py`](backend/tests/test_plan_regimes.py) fails the build
when an artifact stops carrying what the UI quotes.

The capitulation tier is the one lead the study found - and it refused it: 79.39% /
+7.26% on 131 illiquid trades, 53.15% / +0.15% on the clean universe, 60.47% / +2.84%
quarterly, and negative under the survivorship haircut. The app shows the watch list
with every one of those numbers attached, and never as a ticket.
## Data

**The study is a hard dependency.** By default the app reads
`~/Projects/trading-backtest-docs`; override with `TRADING_DOCS_DIR`:

```sh
TRADING_DOCS_DIR=/path/to/study ./trading-suite run
```

- Bars: the normalized local store at `backend/data/market.db` (SQLite, ~887
  names / ~1M rows), imported from the study's `data/raw/*.csv` and manifest.
  The CSVs + manifest remain the provenance of record; the store is the app's
  read path. The plan's default bar source is the store; a missing store falls
  back to the study CSVs, then to live Yahoo.
- Results: `results/*.csv` — the census, the ladder, the holdout, the replay.
- The API also keeps its own cache at `backend/data/cache/cache.db` (SQLite WAL)
  for yfinance/IDX/Intel feeds and the Flow payloads. Delete the file to reset.
  The persisted plans live there too under `computed:plan:*`.

**Weekly data update.** The store is refreshed once a week from Yahoo, through
the study's resumable fetch:

```sh
./trading-suite sync-data            # fetch 5y, repair, import, warm the plan (10-20m)
./trading-suite sync-data --no-fetch # repair + import the current study CSVs (~1m)
```

The sync is exclusive (a second run exits with `lock_busy`), replaces the bar
snapshot atomically, and computes the plan once at the end so the app's next start
does not pay the 26-second screen. It also runs the study's own phantom-bar
repair before importing: a fresh 5-year window can start earlier for the
benchmark than for a ticker whose fetch failed, and the plan's
`no_phantom_bars` integrity check would correctly refuse such a source
(`DATA_UNSAFE`). The systemd timer runs it every Saturday at
09:00 Asia/Jakarta:

```sh
cp systemd/trading-suite-sync.{service,timer} ~/.config/systemd/user/
# edit the checkout path in the service if it is not ~/Projects/trading-suite
systemctl --user daemon-reload
systemctl --user enable --now trading-suite-sync.timer
systemctl --user list-timers trading-suite-sync.timer
journalctl --user -u trading-suite-sync.service
```

The normal plan and daily history then read the store and do not call Yahoo.
Two paths deliberately still do: the explicit **Refresh** button (it needs the
latest bars) and the quote/IDX/Intel feeds whose TTLs are shorter than a week.
Weekly bars cannot be a live quote; the plan labels the data's `as_of` instead
of pretending otherwise.
- **Stockbit.** Flow's explicit broker detail can read Stockbit's own
  `marketdetectors` rows when `STOCKBIT_JWT_TOKEN` is set. That path is optional:
  without a token the proxy falls back to IDX foreign flow plus CMF and says so.
  There is no browser companion and no login endpoint; an operator supplies the
  token as an environment variable.

**Refresh** (the button in the header) pulls the latest daily bars and re-runs the
analysis. Two rules keep it honest: a bar dated **today is refused until 16:02 WIB**
(an unfinished candle is a partial price), and every failed name is counted, because
breadth is a share of the universe. The live tail is merged **in memory** — nothing
is ever written back into the study. The first press fetches the whole universe
as one batched download per ~100 names; later ones are incremental.

**Caching.** The research surfaces persist computed payloads in the same SQLite
WAL cache as the market data (`backend/data/cache/cache.db`). Flow keys are
`flow:v2:*`; the plan uses
`computed:plan:v2:*`, keyed by the store snapshot, the requested session and the
method family. The scanner uses `computed:scan:v2:*` with the universe floor and
frozen cut in the key. A warm plan is ~0.05s against the measured 26s cold
screen; the sync warms it after every import. Bump `PLAN_CACHE_VERSION` or
`SCAN_CACHE_VERSION` in `backend/app/plan/__init__.py` when the rule chain or
universe changes.

- **Flow**: cards, series and validation reports are keyed by their exact inputs
  and served for `FLOW_CACHE_TTL` seconds (default 300). Stale entries are kept
  for `FLOW_CACHE_STALE_DAYS` (default 7) and served with a warning if recompute
  fails. `?refresh=1` bypasses the cache; `GET /api/flow/cache` shows the keys,
  and `POST /api/flow/cache/clear` removes only Flow entries.

## Performance

The hot paths were two different problems: network round trips on the ingest
side, and a pandas window rebuilt per (name, session) on the compute side.
Both now have a measured answer.

- **One batch download per ~100 symbols.** `market.fetch_histories` sends a
  single `yf.download("A B C …")` per chunk instead of one HTTP call per ticker.
  A failed or degraded batch falls back to the throttled per-ticker path.
- **One store pass.** `market_store.read_histories` reads every requested ticker
  in one query and slices the period in memory.
- **Features are computed once, causally.** `app/plan/features.py` builds each
  name's tradable flag, 200-day position, 120-session momentum, 40-session high,
  volatility median/quantile, 60-session turnover, weekly trend and capitulation
  columns once per snapshot. `_evaluate`, `_breadth`, `_relative_strength`,
  `cap_watch` and `panel_history` read columns instead of rebuilding
  `rolling(200)` and `resample("W-FRI")` per query. Values were checked against
  the windowed implementations and the scan/plan/detail payloads are
  byte-identical (`scripts/golden_snapshot.py`).
- **Cleaned frames are a cache, not a re-read.** `StudyBars`/`StoreBars` pickle
  the 886 cleaned frames and their feature columns keyed by the data stamp, so a
  cold process loads them in ~0.2s instead of reading 46 MB of CSVs for ~15s.
- **Support levels and index context are vectorized.** Pivot detection uses
  sliding windows; the index reading is a return matrix with numpy correlations.
- **Charts load lazily.** The 198 KB chart library is injected only when a chart
  scrolls into view; the backtest page starts its two requests together, paper
  starts state + plan together, and the tonight page starts the alert feed beside
  the plan.

Measured on this checkout (886 names, 5 years) by running the same
`scripts/bench_plan.py` against `HEAD~2` and the current tree:

| Path | Before | After | Gain |
| --- | ---: | ---: | ---: |
| Clean frames load | 8.68 s | 0.55 s | 16x |
| Gate pass, cold | 6.40 s | 0.42 s | 15x |
| Plan compute | 6.23 s | 0.12 s | 51x |
| Deep dive, first name | 12.57 s | 0.11 s | **113x** |
| Deep dive, second name | 2.15 s | 0.036 s | 59x |
| Twelve-session breadth/RS panel | 13.4 s | 0.10 s | **134x** |
| Capitulation watch | 7.0 s | 0.007 s | **1000x** |
| Warm `/api/scanner` payload | 14.5 ms | 9.9 ms | cache read |
| Warm `/api/plan` payload | 7.9 ms | 10.0 ms | cache read |

"Before" is the pre-optimization commit on the same machine and study checkout;
"after" is the feature panel, pickled frames and vectorized panels. The 100x
target is met on the deep-dive request (the app's slowest interaction) and the
panel. On a fresh deployment with no persisted artifact, the old server answered
its first `/api/plan` in **27.7 s**; the new one answers in **18 ms** (~1,500x)
because the startup thread has already loaded the frames and the payload. A warm
scanner request was already a SQLite read in the old code, so that particular
comparison is cache-to-cache, not a speedup.

The warm endpoint was already a SQLite read (the sync precomputes the payload);
the cold path is what changed. A first request from a fresh clone still pays
the one-time CSV import and feature build unless the frames cache or the
persisted plan is present.

### Detection accuracy

`scripts/detection_report.py` replays the shipped chain on the study's own bars,
enters at the next open and applies the study's 13/35/95 exit. On this checkout
it finds **151 signals** (2024-09-02 .. 2026-02-27):

| Signal set | n | Win rate | Avg net | Profit factor |
| --- | ---: | ---: | ---: | ---: |
| All shipped-chain signals | 151 | 76.2% | +2.22% | 1.28 |
| Confirmed (close strength + not extended + RS ≥95) | 53 | **84.9%** | **+5.38%** | **2.00** |

The lift is **+8.7 percentage points** and the average trade improves by
+3.2 points after the round-trip cost. Volume confirmation is displayed on the
Ideas card but was *not* the discriminating check in this sample; the report
keeps every variant, including the ones that did not help, in
`backend/data/detection.json`.

The offline network harness remains:

```sh
cd backend && .venv/bin/python scripts/bench_fetch_io.py --tickers 40 --repeats 2
.venv/bin/python scripts/perf_baseline.py
```

At 40 tickers: **16.8×** on the history fetch (8.6s → 0.51s; 40 upstream calls →
1) and **2.7×** on the store read.

## API

The mounted surface is the three tabs plus the hidden pages. The six-repo
consolidation's unused groups (`/api/overview`, `/api/intel`, `/api/screener`,
`/api/validator`, `/api/regime`, `/api/portfolio`, `/api/summary`,
`/api/sentiment`) are gone.

| Endpoint | Notes |
| --- | --- |
| `GET /api/scanner` | every tradable name at one session: compact gate rows, the measured filter registry, universe counts and the index-context reading. `?as_of=` replays an earlier session |
| `GET /api/ideas` | the Ideas board: plan candidates, watchlist triggers, paper positions, why/details and the measured confirmation lift. `?as_of=` replays a session |
| `GET /api/ideas/{ticker}` | one idea, same why/details body |
| `GET /api/plan` | the session's verdict, candidates, watchlist, ranked universe, evidence, IDX tables. `?as_of=` replays an earlier session, `?exit_method=` switches among measured exits |
| `GET /api/plan/method` | rule definitions, the corrected row, the ladder, the horizon list, citations, robustness |
| `GET /api/plan/{ticker}` | one name: gates with run lengths, the why-now run-up, levels, a sized geometry |
| `POST /api/plan/size` | size one order and price its friction, without a universe pass |
| `POST /api/plan/refresh` | start a refresh job (poll `GET /api/plan/refresh/{id}`, stop with `POST …/cancel`) |
| `GET /api/case/{ticker}` | the invest case: fundamental and technical pillars, ownership, filings, news |
| `GET /api/flow/cards` | bounded Flow card scan; `universe=watchlist|movers|plan|tickers`, `limit`, `source` |
| `GET /api/flow/{ticker}` | price + proxy-flow series and parameters for one name |
| `POST /api/flow/validate` | forward-return report for a bounded list of names; vendor parity only with `FLOW_VENDOR_CSV` |
| `POST /api/flow/validate/{ticker}` | the same report for one name |
| `GET /api/flow/health`, `/api/flow/cache` | source availability and cache stats |
| `POST /api/flow/cache/clear` | delete only `flow:v2:*` cache entries |
| `GET /api/backtest/strategies` | every strategy's name and parameters |
| `GET /api/backtest/compare` | every strategy on one target vs buy-and-hold and vs IHSG: stats, base-100 curves, walk-forward flags |
| `GET /api/backtest/{ticker}` | one strategy's backtest: trades, equity, stats and an OOS guard |
| `GET /api/analysis/backtest/{ticker}` | the pullback / breakout / mild-mover pattern tests |
| `GET /api/market/{history,profile,quote,quotes,indices,beta,movers,sectors,forex}` | the market read behind the deep dive and charts |
| `GET /api/paper/state` | the auto-filled paper book, positions and fills; `POST /settle`, `/orders` |
| `GET /api/alerts` | the rule-based alert scan; `GET /api/alerts/feed` is the tonight-page feed |
| `GET /api/health`, `/docs` | health and Swagger |

## Layout

| Path | What it is |
| --- | --- |
| `frontend-native/{index,scanner,ideas,deep,backtest,paper,flow,method}.html` | one static shell per page (header/nav/footer/theme boot) |
| `frontend-native/js/{tonight,scanner,ideas,deep,backtest,paper,flow,method,invest}.js` | one renderer per page; `ideas.js` is the Ideas board |
| `frontend-native/js/{api,format,present,theme,refresh,chart}.js` + `vendor/lightweight-charts.js` | fetch + TTL cache, escaping + units, display copy, theme, refresh job, lazy charts |
| `backend/app/plan/` | the nightly method: `screen`, `features`, `detection`, `method`, `model`, `verdict`, `refresh`, `idx`, `citations`, `bars`, `regimes` |
| `backend/app/flow/` | the research proxy: `technicals`, `lpm`, `sources`, `cards`, `series`, `validate` |
| `backend/app/ideas.py` | the Ideas board: plan candidates + watchlist + paper book, why/details |
| `backend/app/plan/detection.py` | the five confirmation checks and the historical replay behind the measured lift |
| `backend/app/computed_cache.py` | the shared versioned SQLite cache for computed payloads, including the persisted plan |
| `backend/app/market_store.py` | the normalized SQLite daily-bar store imported from the study snapshot |
| `backend/scripts/sync_market.py` | the weekly fetch → import → plan-warm job |
| `backend/scripts/bench_plan.py`, `perf_baseline.py`, `bench_fetch_io.py`, `detection_report.py` | cold/warm pipeline, synthetic hot loops, batch fetch/store, the measured detection replay |
| `systemd/trading-suite-sync.{service,timer}` | the Saturday 09:00 WIB data update |
| `backend/data/market.db` | the local bar store (gitignored; rebuilt by the sync) |
| `backend/app/routers/{plan,scanner,ideas,case,flow,market,analysis,backtest,paper,alerts}.py` | the HTTP seams |
| `backend/tests/test_plan_*.py`, `test_flow_*.py`, `test_case*.py`, `test_market_batch.py` | conformance, citations, sizing, verdict, refresh, regimes; Flow proxy and causality; the invest case; batch fetch/split/fallback/throttle |
| `docs/architecture/*.puml` | diagrams of the **earlier** 5-route desk — not redrawn for this app |
| `trading-suite` | the one runner: backend, frontend, sync, verify |
| `core/` | the Rust edge: static serving, cached plan/scanner reads, indicator kernel, Python proxy |
| `linux/` | the desktop app (Qt Quick + WebEngine shell, CMake) |
| `.github/workflows/{web-app,linux-app,android-app,release}.yml`, `WORKFLOW.md` | GitHub Actions CI/CD per app plus the tagged release; see the CI/CD section below |

`backend/app/plan/README.md` documents the module itself: the seam, the evidence
tiers, the size rule, the verdict machine and what it still cannot claim.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `TRADING_DOCS_DIR` | where the study lives (default `~/Projects/trading-backtest-docs`); also the sync's default `--study-root` |
| `MARKET_DB` | override the local bar store path (default `backend/data/market.db`) |
| `PLAN_CACHE_TTL_SECONDS` | how long a persisted plan remains readable (default 8 days; the computed-cache hard stale is 7 days) |
| `CORS_ORIGINS` | allowed browser origins (defaults include `:3000`, `:5173` and `:4173`) |
| `YFINANCE_CACHE_TTL`, `YFINANCE_HISTORY_CACHE_TTL`, `FOREX_CACHE_TTL` | feed cache lifetimes |
| `STOCKBIT_JWT_TOKEN` | optional Stockbit JWT for Flow's explicit broker detail; without it the proxy falls back to IDX foreign flow and CMF |
| `IDX_PW_CORE` | optional explicit path to a playwright-core `index.js`; the index browser bridge resolves the vendored copy in `backend/vendor/node_modules` first, then the agent installs and npx caches |
| `FLOW_VENDOR_CSV` | optional licensed `date,ticker,lpm` CSV for a vendor-parity report; nothing is scraped |
| `FLOW_CACHE_TTL` / `FLOW_CACHE_TTL_VALIDATE` / `FLOW_CACHE_STALE_DAYS` | Flow cache freshness (300s), validation freshness (3600s), stale retention (7 days) |
| `PLAN_FRAME_CACHE` | set to `0` to disable the pickled frames/features cache |

`.env.example` still lists `NEXT_PUBLIC_API_URL` from the Next.js era; the Vite
frontend reads `VITE_API_URL` instead with the same default.

## Testing

```sh
./trading-suite verify        # backend suite + frontend typecheck
```

- **Backend**: the suite collects 296 tests; the full offline run is the
  pass/fail oracle (`./trading-suite verify`). The plan conformance, citations,
  sizing, verdict, refresh and regime tests need the study checkout at
  `TRADING_DOCS_DIR`; that is an environment requirement, not a code failure.
  Two cases cover the persisted-plan cache and three cover the market store.
  `tests/test_case.py` covers the invest case; `tests/test_market_batch.py`
  covers the batch fetch (both MultiIndex layouts, the flat-frame split, a
  Volume-less frame, the per-ticker fallback and throttle spacing);
  `tests/test_flow_*.py` cover the proxy, technicals, cache and HTTP seam.
  The plan-cache tests clear the persisted plan; `./trading-suite sync-data
  --no-fetch --json` warms it again.
- The plan tests need the study checkout; the conformance tests import the study's
  own signal code. `tests/test_plan_regimes.py` runs the study's own `cap_bounce`
  family against the app's capitulation watch and guards every regime artifact the
  UI quotes.
- `pytest` is **not** in `backend/requirements.txt`. If the venv lacks it:
  `uv pip install --python backend/.venv/bin/python pytest`.
- **Frontend**: `for f in frontend-native/js/*.js; do node --check "$f"; done` (no build step — static files).


## CI/CD on GitHub

![Web app workflow](https://github.com/mariobgsp/trading-suite/actions/workflows/web-app.yml/badge.svg)
![Linux app workflow](https://github.com/mariobgsp/trading-suite/actions/workflows/linux-app.yml/badge.svg)
![Android app workflow](https://github.com/mariobgsp/trading-suite/actions/workflows/android-app.yml/badge.svg)

One workflow per app, all source-controlled in `.github/workflows/`. Full detail — triggers, jobs, artifacts, secrets, and local reproduction commands — lives in [`WORKFLOW.md`](WORKFLOW.md).

| Workflow | Runs on | Jobs | Artifact per run |
| --- | --- | --- | --- |
| `web-app.yml` | push/PR touching `core/`, `backend/`, `frontend-native/`, `trading-suite`, or the workflow itself | Rust test + release build, Python fast suite, frontend `node --check` | `trading-core` binary |
| `linux-app.yml` | push/PR touching `linux/` | CMake Qt6 build, `qmllint`, offscreen `ctest` | `trading-suite-linux` binary |
| `android-app.yml` | push/PR touching `android/` or `frontend-native/` | SDK 36 APK build through `android/build.sh` | `trading-suite.apk` (debug-signed) |
| `release.yml` | tag `v*.*.*` only | calls all three above, then publishes one GitHub Release | all three files on the release |

The Python job checks out the private study repo (`trading-backtest-docs`) when the `STUDY_REPO_TOKEN` secret exists, and runs the full fast suite. Without that secret, only the study-reading tests are skipped (citations, evidence tiers, one verdict test); everything else still runs. Dependabot opens weekly update PRs for GitHub Actions, Cargo, and pip.

Branch protection rules for `main`, `master`, and the per-app `master-*` branches are documented in [WORKFLOW.md](WORKFLOW.md#branch-rules).

Any workflow can also be started by hand from the Actions tab (`workflow_dispatch`).

## Known gaps

- **Docker serve statis.** `docker-compose.yml` menyajikan `frontend-native/` apa adanya
  lewat Caddy di `:80` + API di `:8000`; tidak ada build frontend.
- Leftovers from that era sit at the repo root: `next-env.d.ts`,
  `tsconfig.tsbuildinfo` (both belong to no tool in this repo any more).
- `docs/architecture/*.puml` describe the earlier 5-route desk, not this app.

## License

[MIT](LICENSE)
