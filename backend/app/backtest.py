"""Consolidated backtesting service.

Brings together the backtest logic from three source repos into one
canonical implementation:

- trading-simulator/backtester.py  (simulate_trades: 5% SL / 10% trailing,
  MACD/RSI/Stoch signals, JCI correlation)
- stock-backtester/backend/main.py (run_backtest)
- bot-trading-simulator/core/backtester.py (concepts: equity curve,
  per-trade records, fee/slippage model)

Indicators delegate to the canonical core/indicators.py.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from app import costs
from app.indicators import history_to_frame
from core.indicators import ema, macd, sma, stochastic_oscillator
from core.indicators import rsi as _rsi

STOP_LOSS_PCT = 0.05
TRAILING_STOP_PCT = 0.10
FEE_RATE = costs.BUY_FEE_RATE
SLIPPAGE_RATE = costs.SLIPPAGE_RATE

# Exit geometries. "method" is the study's shipped geometry — docs/21 §5 and
# plan/method.py DEFAULT_EXIT (lt_13_35_95): +13% target, −35% stop, 95-session
# cap. Execution follows the study's fill semantics (§9): the signal bar's
# close is filled at the NEXT session's open, exits are checked from the bar
# after the fill, a gap through a level fills at the open, and an intrabar tie
# fills the stop first. Costs come from app.costs (asymmetric: the sell side
# carries IDX 0.1% PPh final). "legacy" keeps the old 5% stop / 10% trailing
# engine so prior callers can reproduce the old numbers.
EXIT_PROFILES = ("legacy", "method")
DEFAULT_EXIT_PROFILE = "method"
# Fractions, matching the legacy engine's stop_loss_pct convention (+13%/−35%
# is plan/method.py's lt_13_35_95, displayed in percent by the plan).
METHOD_EXIT = (0.13, 0.35, 95)  # target_frac, stop_frac, cap_bars

STRATEGIES = (
    "tsmom",
    "momentum",
    "meanreversion",
    "buyhold",
    "pullback",
    "breakout",
    "mildmover",
    "golden_cross",
    "cross_3_5",
    "cross_9_21",
    "gate_sma200",
)
PATTERN_STRATEGIES = (
    "pullback",
    "breakout",
    "mildmover",
    "golden_cross",
    "cross_3_5",
    "cross_9_21",
    "gate_sma200",
)

# MA-cross family: golden-cross entry, death-cross exit ("stop").
_CROSS_MAS = {
    "golden_cross": ("sma", 20, 50),  # classic trend-following pair
    "cross_3_5": ("ema", 3, 5),  # fast scalp pair
    "cross_9_21": ("ema", 9, 21),  # swing pair
}


TSMOM_LOOKBACK = 252  # ~12 months of trading days

# Indicator warmup before a sub-window's trades count as valid
# (covers SMA50, MACD/RSI/Stoch and the 252-bar TSMOM lookback).
WARMUP_BARS = 260

# The Deep Dive's per-name window: one trading year simulated, with the
# fetch (and therefore the signals) carrying years of warmup behind it.
SIM_WINDOW_BARS = 252


def _signals(df: pd.DataFrame, strategy: str) -> pd.Series:
    """Return +1 buy / -1 sell / 0 hold signal series for a strategy."""
    close_s = pd.Series(df["Close"])
    macd_line, macd_signal_line, _ = macd(close_s)
    rsi_s = _rsi(close_s, 14)
    stoch_k, stoch_d = stochastic_oscillator(df)

    if strategy in _CROSS_MAS:
        # Golden cross -> hold -> death cross ("stop") — nothing in between.
        kind, fast_n, slow_n = _CROSS_MAS[strategy]
        ma = sma if kind == "sma" else ema
        fast, slow = ma(close_s, fast_n), ma(close_s, slow_n)
        sig = pd.Series(0, index=df.index)
        golden = (fast > slow) & (fast.shift(1) <= slow.shift(1))
        death = (fast < slow) & (fast.shift(1) >= slow.shift(1))
        sig[golden] = 1
        sig[death] = -1
        return sig

    if strategy == "pullback":
        # Dip-buy inside an uptrend: price above the 50sma but pulled back
        # below the 20sma with RSI cooling; exit on recovery or hot RSI.
        sig = pd.Series(0, index=df.index)
        sma50 = sma(close_s, 50)
        sma20 = sma(close_s, 20)
        buy = (
            (close_s > sma50)
            & (close_s < sma20)
            & (rsi_s < 45)
            & (sma50 > sma50.shift(5))  # trend still rising
        )
        sell = ((close_s > sma20) & (close_s.shift(1) <= sma20.shift(1))) | (rsi_s > 70)
        sig[buy] = 1
        sig[sell] = -1
        return sig

    if strategy == "breakout":
        # 20-bar high breakout entry; exit when price loses the 10-bar low.
        sig = pd.Series(0, index=df.index)
        prior_high = df["High"].rolling(20).max().shift(1)
        prior_low = df["Low"].rolling(10).min().shift(1)
        sig[close_s >= prior_high] = 1
        sig[close_s < prior_low] = -1
        return sig

    if strategy == "mildmover":
        # Volatility compression: five straight mild days (<2% move) inside a
        # range, betting on expansion; exit once a day moves hard (>4%).
        sig = pd.Series(0, index=df.index)
        chg = close_s.pct_change().abs()
        mild = (chg < 0.02).rolling(5).sum() == 5
        sig[mild & (chg < 0.02)] = 1
        sig[chg > 0.04] = -1
        return sig

    if strategy == "tsmom":
        # Time series momentum (Moskowitz, Ooi & Pedersen 2012): long while
        # the past 12-month own return is positive, exit when it turns
        # negative. One lookback, own price only — deliberately simple.
        ret_12m = close_s.pct_change(TSMOM_LOOKBACK)
        sig = pd.Series(0, index=df.index)
        sig[ret_12m > 0] = 1
        sig[ret_12m < 0] = -1
        return sig

    if strategy == "gate_sma200":
        # Faber (2007) as published: month-end closes against their own
        # 10-month average, judged once a month. Watching the level daily
        # whipsaws an average that was never meant to be watched daily, so
        # the faithful rule trades less and means what it says. A verdict is
        # known at the month's final close; under the method profile the
        # engine fills at the next session's open, never same-bar.
        monthly = close_s.resample("ME").last().dropna()
        verdict = (monthly > monthly.rolling(10).mean()).astype(float)
        daily = verdict.reindex(df.index, method="ffill").fillna(0.0)
        sig = pd.Series(0, index=df.index)
        enter = (daily > 0.5) & (daily.shift(1).fillna(0.0) <= 0.5)
        leave = (daily <= 0.5) & (daily.shift(1).fillna(0.0) > 0.5)
        sig[enter] = 1
        sig[leave] = -1
        return sig

    if strategy == "momentum":
        sig = pd.Series(0, index=df.index)
        cross_up = (macd_line > macd_signal_line) & (
            macd_line.shift(1) <= macd_signal_line.shift(1)
        )
        cross_dn = (macd_line < macd_signal_line) & (
            macd_line.shift(1) >= macd_signal_line.shift(1)
        )
        sig[cross_up] = 1
        sig[cross_dn] = -1
        # oversold bounce adds an extra buy trigger
        sig[(rsi_s < 30) & (rsi_s.shift(1) >= 30)] = 1
        return sig

    if strategy == "meanreversion":
        sig = pd.Series(0, index=df.index)
        # Stoch K/D cross below 80 -> sell; above 20 -> buy (from backtester.py)
        buy = (stoch_k > stoch_d) & (stoch_k.shift(1) <= stoch_d.shift(1)) & (stoch_d < 20)
        sell = (stoch_k < stoch_d) & (stoch_k.shift(1) >= stoch_d.shift(1)) & (stoch_d > 80)
        sig[buy] = 1
        sig[sell] = -1
        sig[rsi_s < 25] = 1
        sig[rsi_s > 75] = -1
        return sig

    # buyhold
    sig = pd.Series(0, index=df.index)
    sig.iloc[0] = 1
    return sig


def _f(value: Any, default: float = 0.0) -> float:
    """NaN-safe float conversion for DataFrame cell values."""
    try:
        v = float(value)
        return v if not math.isnan(v) else default
    except (TypeError, ValueError):
        return default


def _idx_date(idx: Any) -> str:
    """Safe date formatting for a DataFrame index element."""
    if hasattr(idx, "date"):
        return str(idx.date())
    return str(idx)


def run_backtest(
    history: list[dict[str, Any]],
    strategy: str = "momentum",
    initial_capital: float = 10_000_000.0,
    stop_loss_pct: float = STOP_LOSS_PCT,
    trailing_stop_pct: float = TRAILING_STOP_PCT,
    fee_rate: float = FEE_RATE,
    slippage_rate: float = SLIPPAGE_RATE,
    start_idx: int | None = None,
    exit_profile: str = DEFAULT_EXIT_PROFILE,
) -> dict[str, Any]:
    """Run a backtest over history records.

    Returns trades, equity curve, and performance stats. Mirrors the
    fill semantics of trading-simulator/backtester.py:simulate_trades but
    adds an equity curve, per-trade records and fees/slippage.

    ``start_idx`` skips simulation of the first N bars (indicator warmup)
    while still computing signals over the full series.
    ``exit_profile`` selects the exit geometry: "method" (study's 13/35/95,
    next-open fills, costs from app.costs) or "legacy" (5% stop / 10%
    trailing, close fills, same cost model).
    """
    if strategy not in STRATEGIES:
        strategy = "momentum"
    if exit_profile not in EXIT_PROFILES:
        exit_profile = DEFAULT_EXIT_PROFILE
    df = history_to_frame(history)
    full = df  # signals read the full series, warmup included (see docstring)
    if start_idx:
        if start_idx >= len(df) - 30:
            return {
                "error": "Not enough data after warmup (need >= 30 bars)",
                "trades": [],
                "equity": [],
                "stats": {},
            }
        df = df.iloc[start_idx:].reset_index(drop=False)
        df = df.set_index(df.columns[0])
    if len(df) < 30:
        return {
            "error": "Not enough data (need >= 30 bars)",
            "trades": [],
            "equity": [],
            "stats": {},
        }

    signals = _signals(full, strategy)

    method = exit_profile == "method"
    target_pct, method_stop_pct, cap_bars = METHOD_EXIT if method else (0.0, stop_loss_pct, 0)

    # Vectorized pre-extract: one pass over the frame into plain float arrays
    # so the per-bar loop avoids Series construction + .loc lookups.
    # coerce mirrors the old per-bar _f() (non-numeric -> 0.0, non-finite -> 0.0).
    def _col(name: str) -> Any:
        arr = np.asarray(pd.to_numeric(df[name], errors="coerce"), dtype=float)
        return np.where(np.isfinite(arr), arr, 0.0)

    closes = _col("Close")
    opens = _col("Open")
    lows = _col("Low")
    highs = _col("High")
    sig = signals.reindex(df.index).fillna(0).to_numpy(dtype=int, copy=False)
    dates = [_idx_date(d) for d in df.index]
    n = len(df)

    trades: list[dict[str, Any]] = []
    equity: list[dict[str, Any]] = []
    cash = initial_capital
    bars_held = 0
    holding = False
    pending = False  # method: a signal seen at close, filled at the next open
    entry_price = 0.0
    buy_cost = 0.0  # total cash out at entry, fees + slippage included
    entry_date = None
    shares = 0
    highest_price = 0.0
    bars_in_trade = 0

    for i in range(n):
        close = closes[i] if math.isfinite(closes[i]) else 0.0
        open_ = opens[i] if math.isfinite(opens[i]) else 0.0
        low = lows[i] if math.isfinite(lows[i]) else 0.0
        high = highs[i] if math.isfinite(highs[i]) else 0.0
        date_str = dates[i]

        if method and pending and not holding:
            # The signal bar's close is bought at this bar's open (study §9).
            pending = False
            if open_ > 0:
                fill = costs.buy_fill_price(open_)
                raw_shares = int(cash // max(fill * (1 + costs.BUY_FEE_RATE), 1.0))
                lot_shares = costs.lots(raw_shares)
                if lot_shares > 0:  # one lot unaffordable → the signal is skipped
                    holding = True
                    entry_price = fill
                    buy_cost = costs.buy_cash(open_, lot_shares)
                    shares = lot_shares
                    cash -= buy_cost
                    entry_date = date_str
                    highest_price = fill
                    bars_in_trade = 0

        if not method and not holding and sig[i] == 1:
            holding = True
            entry_price = costs.buy_fill_price(close)
            entry_date = date_str
            try:
                shares = int(cash // max(entry_price * (1 + fee_rate), 1.0))
            except (ValueError, ZeroDivisionError):
                shares = 0
            buy_cost = shares * entry_price * (1 + fee_rate)
            cash -= buy_cost
            highest_price = entry_price

        if holding:
            highest_price = max(highest_price, high)

            trigger = None
            exit_price = close

            if method:
                # Exits are checked from the bar AFTER the fill (study §9);
                # a gap through a level fills at the open; stop before target.
                if bars_in_trade > 0:
                    stop_level = entry_price * (1 - method_stop_pct)
                    target_level = entry_price * (1 + target_pct)
                    if open_ <= stop_level:
                        trigger, exit_price = "Stop (gap)", open_
                    elif low <= stop_level:
                        trigger, exit_price = "Stop", stop_level
                    elif open_ >= target_level:
                        trigger, exit_price = "Target (gap)", open_
                    elif high >= target_level:
                        trigger, exit_price = "Target", target_level
                    elif bars_in_trade >= cap_bars:
                        trigger, exit_price = "Time Cap", close
            else:
                if low <= entry_price * (1 - stop_loss_pct):
                    trigger = "Stop Loss"
                    exit_price = entry_price * (1 - stop_loss_pct)
                elif low <= highest_price * (1 - trailing_stop_pct) and highest_price > entry_price:
                    trigger = "Trailing Stop"
                    exit_price = highest_price * (1 - trailing_stop_pct)
                elif sig[i] == -1:
                    trigger = "Exit Signal"
                    exit_price = close

            if trigger:
                proceeds = costs.sell_cash(exit_price, shares)
                cash += proceeds
                profit_pct = (costs.sell_fill_price(exit_price) - entry_price) / entry_price * 100
                trades.append(
                    {
                        "entry_date": entry_date,
                        "exit_date": date_str,
                        "trigger": trigger,
                        "entry_price": round(entry_price, 4),
                        "exit_price": round(costs.sell_fill_price(exit_price), 4),
                        "shares": shares,
                        "profit_pct": round(profit_pct, 2),
                        "pnl_idr": round(proceeds - buy_cost, 0),
                    }
                )
                holding = False
                shares = 0
                highest_price = 0.0
                buy_cost = 0.0
                bars_in_trade = 0
            else:
                bars_in_trade += 1

        if method and not holding and not pending and sig[i] == 1:
            pending = True

        bars_held += 1 if holding else 0
        equity_value = cash + (shares * close if holding else 0)
        equity.append({"date": date_str, "value": round(equity_value, 0)})

    # Mark-to-market final position
    if holding:
        last_close = _f(df["Close"].iloc[-1])
        final_value = cash + shares * last_close
        final_pnl = final_value - initial_capital
        trades.append(
            {
                "entry_date": entry_date,
                "exit_date": _idx_date(df.index[-1]),
                "trigger": "Open Position (MTM)",
                "entry_price": round(entry_price, 4),
                "exit_price": round(last_close, 4),
                "shares": shares,
                "profit_pct": round((last_close - entry_price) / entry_price * 100, 2),
                "pnl_idr": round(final_pnl, 0),
            }
        )

    stats = _compute_stats(trades, equity, initial_capital, df, strategy, bars_held)
    return {"trades": trades, "equity": equity, "stats": stats}


def _compute_stats(
    trades: list[dict[str, Any]],
    equity: list[dict[str, Any]],
    initial_capital: float,
    df: pd.DataFrame,
    strategy: str,
    bars_held: int = 0,
) -> dict[str, Any]:
    wins = [t for t in trades if t["profit_pct"] > 0]
    losses = [t for t in trades if t["profit_pct"] <= 0]

    if equity:
        values = [e["value"] for e in equity]
        peak = values[0]
        max_dd = 0.0
        for v in values:
            peak = max(peak, v)
            if peak > 0:
                max_dd = min(max_dd, (v - peak) / peak)
        final_value = values[-1]
        total_return = (final_value - initial_capital) / initial_capital * 100
    else:
        max_dd, final_value, total_return = 0.0, initial_capital, 0.0

    buyhold_ret = 0.0
    if len(df) >= 2:
        first_close = _f(df["Close"].iloc[0])
        last_close = _f(df["Close"].iloc[-1])
        if first_close > 0:
            buyhold_ret = (last_close - first_close) / first_close * 100

    # Annualized return approximation over the bar span
    n_days = max(len(df), 1)
    years = n_days / 252
    annualized = (
        ((1 + total_return / 100) ** (1 / years) - 1) * 100
        if years > 0 and total_return > -100
        else 0.0
    )

    avg_win = sum(t["profit_pct"] for t in wins) / len(wins) if wins else 0.0
    avg_loss = sum(t["profit_pct"] for t in losses) / len(losses) if losses else 0.0

    return {
        "strategy": strategy,
        "total_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "avg_win_pct": round(avg_win, 2),
        "avg_loss_pct": round(avg_loss, 2),
        "total_return_pct": round(total_return, 2),
        "annualized_return_pct": round(annualized, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "final_value": round(final_value, 0),
        "time_in_market_pct": round((bars_held / len(df)) * 100, 1) if len(df) else 0.0,
        "buyhold_return_pct": round(buyhold_ret, 2),
        "profit_factor": round(
            sum(t["profit_pct"] for t in wins) / abs(sum(t["profit_pct"] for t in losses)), 2
        )
        if losses and sum(t["profit_pct"] for t in losses) != 0
        else None,
        "fees_pct": fee_note(),
    }


def fee_note() -> str:
    return (
        f"buy {costs.BUY_FEE_RATE * 100:.2f}% + sell {costs.SELL_FEE_RATE * 100:.2f}% "
        f"(incl PPh final 0.1%) + slippage {costs.SLIPPAGE_RATE * 100:.2f}%"
    )


def walk_forward(
    history: list[dict[str, Any]],
    strategy: str,
    initial_capital: float = 10_000_000.0,
) -> dict[str, Any] | None:
    """Rough out-of-sample check: backtest the first half (in-sample) and
    the second half (out-of-sample, with a warmup overlap so indicators
    are defined). Flags when a strategy only worked in-sample.

    Fixed-rule strategies aren't tuned on this data, so this is an
    underperformance guard, not a full walk-forward optimization harness.
    Returns None when there isn't enough data to split meaningfully.
    """
    n = len(history)
    half = n // 2
    if half < WARMUP_BARS + 30 or n - half < 30:
        return None
    ins = run_backtest(history[:half], strategy, initial_capital)
    oos = run_backtest(
        history[half - WARMUP_BARS :], strategy, initial_capital, start_idx=WARMUP_BARS
    )
    is_stats, oos_stats = ins.get("stats") or {}, oos.get("stats") or {}
    if "total_return_pct" not in is_stats or "total_return_pct" not in oos_stats:
        return None
    is_ret = round(_f(is_stats.get("total_return_pct")), 2)
    oos_ret = round(_f(oos_stats.get("total_return_pct")), 2)
    # Consistent = OOS didn't lose money while IS made it.
    consistent = not (is_ret > 0 and oos_ret < 0)
    return {
        "is_return_pct": is_ret,
        "oos_return_pct": oos_ret,
        "consistent": consistent,
    }


def pattern_backtests(ticker: str, force: bool = False) -> dict[str, Any]:
    """Run the pattern strategies over the trailing year of one name's bars.

    Three years are fetched so every indicator - SMA50, the gate's 10-month
    average - enters its simulated year already warm; the engine simulates
    only the trailing SIM_WINDOW_BARS while signals read the full fetch.
    Buy-and-hold over the same window rides along in each row's stats.
    """
    # Late import avoids a market <-> backtest cycle at module load.
    from app.market import fetch_history

    history = fetch_history(ticker, period="3y", interval="1d", force=force)
    window = max(len(history) - SIM_WINDOW_BARS, 0) or None
    strategies: dict[str, Any] = {}
    for strat in PATTERN_STRATEGIES:
        out = run_backtest(history, strategy=strat, start_idx=window)
        trades = out.get("trades") or []
        strategies[strat] = {
            "label": STRATEGY_LABELS.get(strat, strat),
            "stats": out.get("stats") or {},
            "error": out.get("error"),
            "recent_trades": trades[-3:][::-1],  # newest first
        }
    return {
        "ticker": ticker,
        "available": len(history) >= 30,
        "bars": len(history) - (window or 0),
        "fee_note": fee_note(),
        "strategies": strategies,
    }


# ── compare-all: every strategy on one target, versus the index ──────────────

BENCHMARK_TICKER = "^JKSE"

STRATEGY_LABELS = {
    "tsmom": "TSMOM 12 bln",
    "momentum": "MACD cross + RSI bounce",
    "meanreversion": "Mean reversion Stoch/RSI",
    "buyhold": "Buy & hold (target)",
    "pullback": "Pullback within uptrend",
    "breakout": "Breakout 20-bar high",
    "mildmover": "Volatility compression",
    "golden_cross": "Golden cross SMA 20/50",
    "cross_3_5": "Cross EMA 3/5",
    "cross_9_21": "Cross EMA 9/21",
    "gate_sma200": "Gerbang SMA 200 (close bulanan)",
}

STRATEGY_KIN = {
    "tsmom": "trend",
    "momentum": "trend",
    "golden_cross": "trend",
    "breakout": "trend",
    "gate_sma200": "trend",
    "pullback": "pullback",
    "mildmover": "volatility",
    "meanreversion": "reversal",
    "cross_3_5": "scalp",
    "cross_9_21": "scalp",
    "buyhold": "baseline",
}


def _hold_curve(history: list[dict[str, Any]], capital: float, dates: list[str] | None = None):
    """
    Capital grown by the target's own closes; optional date alignment.

    The optional dates list restricts the curve to the sessions the strategies
    actually traded: buy-and-hold measured over a different listing span is a
    different investment, not a comparison.
    """
    closes: dict[str, float] = {}
    for record in history:
        close = _f(record.get("Close") or record.get("close"))
        day = record.get("date")
        if close <= 0 or day is None:
            continue
        date_str = _idx_date(day)
        if date_str not in closes:
            closes[date_str] = close
    if not closes:
        return None, None
    ordered = sorted(closes.items())
    if dates:
        wanted = set(dates)
        ordered = [(day, close) for day, close in ordered if day in wanted]
        if not ordered:
            return None, None
    base = ordered[0][1]
    curve = [{"date": day, "value": round(capital * close / base, 2)} for day, close in ordered]
    total = (ordered[-1][1] / base - 1.0) * 100.0
    return curve, round(total, 2)


def _normalize_curve(equity: list[dict[str, Any]] | None):
    """Strategy equity rescaled so the first realised bar is the base (100)."""
    if not equity:
        return None
    finite = [e for e in equity if _f(e.get("value")) > 0]
    if len(finite) < 2:
        return None
    base = _f(finite[0]["value"])
    return [{"date": e["date"], "value": round(_f(e["value"]) / base * 100.0, 2)} for e in finite]


def compare_all(
    history: list[dict[str, Any]],
    capital: float = 10_000_000.0,
    bench_history: list[dict[str, Any]] | None = None,
    start_idx: int | None = None,
) -> dict[str, Any]:
    """
    Every strategy in STRATEGIES on one target, versus its own buy-and-hold.

    A benchmark history, when given, additionally supplies the index
    buy-and-hold so the table can report alpha against IHSG and not only
    against the target itself. Strategy failures are per-row values, never
    request failures: one division by zero must not cost the whole table.
    ``start_idx`` trims the simulated span for every method at once — curves
    that span different windows are not comparable.
    """
    rows: list[dict[str, Any]] = []
    dates: list[str] = []

    for strategy in STRATEGIES:
        if strategy == "buyhold":
            # Synthesized below from the hold curve: the engine's generic
            # stop/trailing rules would mangle a keep-forever book.
            continue
        # One window for every method: the fetch may be a longer TSMOM-warmup
        # span, so each strategy simulates only the requested tail while
        # signals still read the full series (start_idx semantics).
        start = start_idx
        try:
            out = run_backtest(history, strategy, capital, start_idx=start)
            stats = out.get("stats") or {}
            if "total_return_pct" not in stats:
                rows.append(
                    {
                        "strategy": strategy,
                        "label": STRATEGY_LABELS.get(strategy, strategy),
                        "kin": STRATEGY_KIN.get(strategy, ""),
                        "error": out.get("error") or "no stats",
                    }
                )
                continue
            curve = _normalize_curve(out.get("equity"))
            dates = [point["date"] for point in curve] if curve else dates
            wf = walk_forward(history, strategy, capital)
            rows.append(
                {
                    "strategy": strategy,
                    "label": STRATEGY_LABELS.get(strategy, strategy),
                    "kin": STRATEGY_KIN.get(strategy, ""),
                    "stats": stats,
                    "walk_forward": wf,
                    "curve": curve,
                    "time_in_market_pct": stats.get("time_in_market_pct"),
                }
            )
        except Exception as exc:  # noqa: BLE001 - one bad strategy cannot kill the table
            rows.append(
                {
                    "strategy": strategy,
                    "label": STRATEGY_LABELS.get(strategy, strategy),
                    "kin": STRATEGY_KIN.get(strategy, ""),
                    "error": str(exc)[:200],
                }
            )

    target_curve, target_total = _hold_curve(history, capital, dates or None)
    bench_curve, bench_total = (
        _hold_curve(bench_history, capital, dates or None) if bench_history else (None, None)
    )

    # The baseline's own row, measured off the hold curve instead of the
    # engine: one order, no stop, mark-to-market through every session.
    if target_curve and target_total is not None:
        values = [point["value"] for point in target_curve]
        peak = values[0]
        max_dd = 0.0
        for value in values:
            peak = max(peak, value)
            if peak > 0:
                max_dd = min(max_dd, (value - peak) / peak)
        years = max(len(values) / 252.0, 1e-9)
        cagr = (
            ((1.0 + target_total / 100.0) ** (1.0 / years) - 1.0) * 100.0
            if target_total > -100.0
            else -100.0
        )
        rows.append(
            {
                "strategy": "buyhold",
                "label": STRATEGY_LABELS["buyhold"],
                "kin": STRATEGY_KIN["buyhold"],
                "stats": {
                    "strategy": "buyhold",
                    "total_trades": 1,
                    "wins": 1 if target_total > 0 else 0,
                    "losses": 1 if target_total <= 0 else 0,
                    "win_rate": 100.0 if target_total > 0 else 0.0,
                    "avg_win_pct": target_total if target_total > 0 else 0.0,
                    "avg_loss_pct": target_total if target_total <= 0 else 0.0,
                    "total_return_pct": round(target_total, 2),
                    "annualized_return_pct": round(cagr, 2),
                    "max_drawdown_pct": round(max_dd * 100.0, 2),
                    "final_value": values[-1],
                    "time_in_market_pct": 100.0,
                    "buyhold_return_pct": round(target_total, 2),
                    "profit_factor": None,
                    "fees_pct": fee_note(),
                },
                "walk_forward": None,
                # The curve joins the chart in base-100 units like every other
                # series; the stats above keep the capital-priced totals.
                "curve": [
                    {"date": point["date"], "value": round(value / values[0] * 100.0, 2)}
                    for point, value in zip(target_curve, values)
                ],
                "time_in_market_pct": 100.0,
                "alpha_vs_index_pct": None,
            }
        )

    for row in rows:
        alpha = None
        # Alpha prices against the index when its history came back, and
        # against the target's own buy-and-hold otherwise (for an ^JKSE run
        # the two are the same comparison).
        basis = bench_total if bench_total is not None else target_total
        if "stats" in row and basis is not None and row["strategy"] != "buyhold":
            alpha = round((row["stats"].get("total_return_pct") or 0.0) - basis, 2)
        row["alpha_vs_index_pct"] = alpha

    return {
        "strategies": rows,
        "hold_target": {"curve": target_curve, "total_pct": target_total},
        "hold_index": {"curve": bench_curve, "total_pct": bench_total},
        "fees": {
            "buy_fee_rate": costs.BUY_FEE_RATE,
            "sell_fee_rate": costs.SELL_FEE_RATE,
            "slippage_rate": costs.SLIPPAGE_RATE,
            "note": fee_note(),
            "exit_profile": DEFAULT_EXIT_PROFILE,
            "exit_note": "target +13% / stop −35% / cap 95 bar — geometry studi (docs/21 §5)",
        },
        "capital": capital,
    }
