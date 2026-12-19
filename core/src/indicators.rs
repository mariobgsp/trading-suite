//! Indicator bundle kernel, transliterated from backend/app/indicators.py.
//!
//! The contract is the Python one, down to its quirks: rolling windows need a
//! full window (pandas default min_periods = window), a NaN inside a rolling
//! window poisons that window, ewm skips NaN but counts rows toward
//! min_periods, stoch fills non-finite raw values with 50, and every output is
//! rounded to 4dp with non-finite mapped to null. The golden test in
//! tests/indicators_golden.rs diffs this against the Python output.
//!
//! Input records keep the market-service shape history_to_frame consumes:
//! {date, open, high, low, close, volume}, sorted ascending by date.

use serde_json::{json, Map, Value};

type Series = Vec<Option<f64>>;

fn num(rec: &Value, key: &str) -> f64 {
    match rec.get(key) {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(f64::NAN),
        Some(Value::String(s)) => s.trim().parse().unwrap_or(f64::NAN),
        _ => f64::NAN,
    }
}

fn col(records: &[Value], key: &str) -> Vec<f64> {
    records.iter().map(|r| num(r, key)).collect()
}

fn fin(v: Option<f64>) -> Option<f64> {
    v.filter(|x| x.is_finite())
}

/// Rolling sum/mean/min/max with pandas defaults: full window required, any
/// non-finite inside the window poisons the result.
fn rolling<F: Fn(&[f64]) -> f64>(x: &[f64], period: usize, f: F) -> Series {
    let n = x.len();
    let mut out = vec![None; n];
    if period == 0 || n < period {
        return out;
    }
    for i in (period - 1)..n {
        let w = &x[i + 1 - period..=i];
        if w.iter().any(|v| !v.is_finite()) {
            continue;
        }
        out[i] = fin(Some(f(w)));
    }
    out
}

/// Kahan compensated sum — pandas rolling aggregations use compensated
/// summation, and window sums near a 4dp rounding boundary flip on naive
/// left-to-right addition.
fn kahan(w: &[f64]) -> f64 {
    let mut sum = 0.0f64;
    let mut comp = 0.0f64;
    for v in w {
        let y = v - comp;
        let t = sum + y;
        comp = (t - sum) - y;
        sum = t;
    }
    sum
}

fn sma(x: &[f64], period: usize) -> Series {
    rolling(x, period, |w| kahan(w) / period as f64)
}

fn rolling_sum(x: &[f64], period: usize) -> Series {
    rolling(x, period, kahan)
}

fn rolling_min(x: &[f64], period: usize) -> Series {
    rolling(x, period, |w| w.iter().cloned().fold(f64::INFINITY, f64::min))
}

fn rolling_max(x: &[f64], period: usize) -> Series {
    rolling(x, period, |w| w.iter().cloned().fold(f64::NEG_INFINITY, f64::max))
}

fn zip(a: &Series, b: &Series, f: impl Fn(f64, f64) -> f64) -> Series {
    a.iter()
        .zip(b.iter())
        .map(|(x, y)| match (x, y) {
            (Some(u), Some(v)) => fin(Some(f(*u, *v))),
            _ => None,
        })
        .collect()
}

/// pandas ewm(alpha, adjust=False, min_periods): NaN inputs do not update the
/// state and emit None, but they do count toward min_periods.
fn ewm_alpha(x: &[f64], alpha: f64, min_periods: usize) -> Series {
    let mut state: Option<f64> = None;
    let mut out = Vec::with_capacity(x.len());
    for (i, v) in x.iter().enumerate() {
        if v.is_finite() {
            state = Some(match state {
                None => *v,
                Some(s) => alpha * v + (1.0 - alpha) * s,
            });
        }
        if i + 1 >= min_periods {
            // pandas ewm(skipna=True) carries the last state across NaN inputs
            out.push(match state {
                Some(s) => fin(Some(s)),
                None => None,
            });
        } else {
            out.push(None);
        }
    }
    out
}

fn ema(x: &[f64], span: usize) -> Series {
    ewm_alpha(x, 2.0 / (span as f64 + 1.0), 0)
}

fn rsi(close: &[f64], period: usize) -> Series {
    let n = close.len();
    // delta.where(delta > 0, 0): down days and the first row are 0, not NaN
    let mut gain = vec![0.0f64; n];
    let mut loss = vec![0.0f64; n];
    for i in 1..n {
        let d = close[i] - close[i - 1];
        if d > 0.0 {
            gain[i] = d;
        } else if d < 0.0 {
            loss[i] = -d;
        }
    }
    let alpha = 1.0 / period as f64;
    let ag = ewm_alpha(&gain, alpha, period);
    let al = ewm_alpha(&loss, alpha, period);
    ag.iter()
        .zip(al.iter())
        .map(|(g, l)| match (g, l) {
            (Some(gv), Some(lv)) => {
                if *lv == 0.0 {
                    None // avg_loss.replace(0, nan) in pandas; division by nan -> nan
                } else {
                    fin(Some(100.0 - 100.0 / (1.0 + gv / lv)))
                }
            }
            _ => None,
        })
        .collect()
}

fn atr(high: &[f64], low: &[f64], close: &[f64], period: usize) -> Series {
    let n = high.len();
    let mut tr = vec![f64::NAN; n];
    for i in 0..n {
        let mut best: Option<f64> = None;
        let mut consider = |v: f64| {
            if v.is_finite() {
                best = Some(match best {
                    None => v,
                    Some(b) => b.max(v),
                });
            }
        };
        consider(high[i] - low[i]);
        if i > 0 {
            consider((high[i] - close[i - 1]).abs());
            consider((low[i] - close[i - 1]).abs());
        }
        if let Some(b) = best {
            tr[i] = b;
        }
    }
    sma(&tr, period)
}

fn macd(close: &[f64]) -> (Series, Series, Series) {
    let fast = ema(close, 12);
    let slow = ema(close, 26);
    let line = zip(&fast, &slow, |a, b| a - b);
    let line_raw: Vec<f64> = line.iter().map(|v| v.unwrap_or(f64::NAN)).collect();
    let signal = ema(&line_raw, 9);
    let hist = zip(&line, &signal, |a, b| a - b);
    (line, signal, hist)
}

fn stochastic(
    high: &[f64],
    low: &[f64],
    close: &[f64],
    k_period: usize,
    d_period: usize,
    smooth_k: usize,
) -> (Series, Series) {
    let ll = rolling_min(low, k_period);
    let hh = rolling_max(high, k_period);
    let raw: Vec<f64> = (0..close.len())
        .map(|i| {
            let v = match (ll[i], hh[i]) {
                (Some(l), Some(h)) => (close[i] - l) / (h - l) * 100.0,
                _ => f64::NAN,
            };
            // pandas: replace inf/-inf with 50, then fillna(50)
            if v.is_finite() {
                v
            } else {
                50.0
            }
        })
        .collect();
    let k = sma(&raw, smooth_k);
    let k_raw: Vec<f64> = k.iter().map(|v| v.unwrap_or(f64::NAN)).collect();
    let d = sma(&k_raw, d_period);
    (k, d)
}

fn obv(close: &[f64], volume: &[f64]) -> Series {
    let mut cum = 0.0f64;
    let mut out = Vec::with_capacity(close.len());
    for i in 0..close.len() {
        let dir = if i == 0 {
            0.0
        } else {
            let d = close[i] - close[i - 1];
            if d > 0.0 {
                1.0
            } else if d < 0.0 {
                -1.0
            } else {
                0.0
            }
        };
        let term = volume[i] * dir;
        if term.is_finite() {
            cum += term;
            out.push(fin(Some(cum)));
        } else {
            out.push(None); // cumsum(skipna=True): nan stays nan, cum carries on
        }
    }
    out
}

fn vwap(high: &[f64], low: &[f64], close: &[f64], volume: &[f64], period: usize) -> Series {
    let tp_vol: Vec<f64> = (0..close.len())
        .map(|i| (high[i] + low[i] + close[i]) / 3.0 * volume[i])
        .collect();
    let num = rolling_sum(&tp_vol, period);
    let den = rolling_sum(volume, period);
    num.iter()
        .zip(den.iter())
        .map(|(a, b)| match (a, b) {
            (Some(u), Some(v)) if *v != 0.0 => fin(Some(u / v)),
            _ => None,
        })
        .collect()
}

fn cmf(high: &[f64], low: &[f64], close: &[f64], volume: &[f64], period: usize) -> Series {
    let mf_vol: Vec<f64> = (0..close.len())
        .map(|i| {
            let denom = high[i] - low[i];
            if denom == 0.0 || !denom.is_finite() {
                f64::NAN
            } else {
                ((close[i] - low[i]) - (high[i] - close[i])) / denom * volume[i]
            }
        })
        .collect();
    let num = rolling_sum(&mf_vol, period);
    let den = rolling_sum(volume, period);
    num.iter()
        .zip(den.iter())
        .map(|(a, b)| match (a, b) {
            (Some(u), Some(v)) if *v != 0.0 => fin(Some(u / v)),
            _ => None,
        })
        .collect()
}

fn mfi(
    high: &[f64],
    low: &[f64],
    close: &[f64],
    volume: &[f64],
    period: usize,
) -> Series {
    let n = close.len();
    let mut pos_raw = vec![0.0f64; n];
    let mut neg_raw = vec![0.0f64; n];
    let mut prev_tp: Option<f64> = None;
    for i in 0..n {
        let tp = (high[i] + low[i] + close[i]) / 3.0;
        if let Some(prev) = prev_tp {
            let chg = tp - prev;
            let raw_mf = tp * volume[i];
            // .where(cond, 0.0): the unpicked branch is 0 even if raw_mf is nan
            if chg > 0.0 {
                pos_raw[i] = raw_mf;
            }
            if chg < 0.0 {
                neg_raw[i] = raw_mf;
            }
        }
        prev_tp = Some(tp);
    }
    let pos = rolling_sum(&pos_raw, period);
    let neg = rolling_sum(&neg_raw, period);
    pos.iter()
        .zip(neg.iter())
        .map(|(a, b)| match (a, b) {
            // ratio = pos / neg.replace(0, nan); 100 - 100 / (1 + ratio)
            (Some(u), Some(v)) if *v != 0.0 => fin(Some(100.0 - 100.0 / (1.0 + u / v))),
            _ => None,
        })
        .collect()
}

fn psar(high: &[f64], low: &[f64]) -> Series {
    let n = high.len();
    let mut out = vec![None; n];
    if n < 2 {
        return out;
    }
    let (mut sar, mut ep, mut af, mut trend) = (low[0], high[0], 0.02f64, 1i32);
    out[0] = fin(Some(sar));
    for i in 1..n {
        sar += af * (ep - sar);
        if trend == 1 {
            if i >= 2 {
                sar = sar.min(low[i - 2]);
            }
            sar = sar.min(low[i - 1]);
            if low[i] < sar {
                trend = -1;
                sar = ep;
                ep = low[i];
                af = 0.02;
            } else if high[i] > ep {
                ep = high[i];
                af = (af + 0.02).min(0.2);
            }
        } else {
            if i >= 2 {
                sar = sar.max(high[i - 2]);
            }
            sar = sar.max(high[i - 1]);
            if high[i] > sar {
                trend = 1;
                sar = ep;
                ep = high[i];
                af = 0.02;
            } else if low[i] < ep {
                ep = low[i];
                af = (af + 0.02).min(0.2);
            }
        }
        out[i] = fin(Some(sar));
    }
    out
}

fn ad_line(high: &[f64], low: &[f64], close: &[f64], volume: &[f64]) -> Series {
    let mut cum = 0.0f64;
    let mut out = Vec::with_capacity(close.len());
    for i in 0..close.len() {
        let denom = high[i] - low[i];
        let mfm = if denom == 0.0 || !denom.is_finite() {
            0.0 // fillna(0.0) after the 0 -> nan replace
        } else {
            ((close[i] - low[i]) - (high[i] - close[i])) / denom
        };
        let term = mfm * volume[i];
        if term.is_finite() {
            cum += term;
            out.push(fin(Some(cum)));
        } else {
            out.push(None);
        }
    }
    out
}

fn clean(s: &Series) -> Vec<Value> {
    s.iter()
        .map(|v| match v {
            // Python round() is round-half-even; match it so 4dp boundaries land alike
            Some(x) if x.is_finite() => json!((x * 10000.0).round_ties_even() / 10000.0),
            _ => Value::Null,
        })
        .collect()
}

fn date_key(rec: &Value) -> String {
    match rec.get("date") {
        Some(Value::String(s)) => s.chars().take(10).collect(),
        _ => String::new(),
    }
}

fn date_out(rec: &Value) -> String {
    match rec.get("date") {
        Some(Value::String(s)) if s.len() == 10 => format!("{s} 00:00:00"),
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
        None => String::new(),
    }
}

/// Same bundle shape as app.indicators.compute_indicators:
/// {"columns": {...}, "latest": {...}}.
pub fn compute_bundle(history: &[Value]) -> Value {
    if history.is_empty() {
        return json!({"columns": {}, "latest": {}});
    }
    let mut records: Vec<Value> = history.to_vec();
    records.sort_by(|a, b| date_key(a).cmp(&date_key(b)));

    let open = col(&records, "open");
    let high = col(&records, "high");
    let low = col(&records, "low");
    let close = col(&records, "close");
    let volume = col(&records, "volume");
    let _ = open; // part of the shared contract; no indicator here reads it

    let (macd_line, macd_signal, macd_hist) = macd(&close);
    let (stoch_k, stoch_d) = stochastic(&high, &low, &close, 10, 3, 3);

    let mut cols: Vec<(&str, Series)> = vec![
        ("sma20", sma(&close, 20)),
        ("sma50", sma(&close, 50)),
        ("sma200", sma(&close, 200)),
        ("ema9", ema(&close, 9)),
        ("ema21", ema(&close, 21)),
        ("rsi", rsi(&close, 14)),
        ("atr", atr(&high, &low, &close, 14)),
        ("macd_0", macd_line),
        ("macd_1", macd_signal),
        ("macd_2", macd_hist),
        ("stoch_0", stoch_k),
        ("stoch_1", stoch_d),
        ("obv", obv(&close, &volume)),
        ("vwap", vwap(&high, &low, &close, &volume, 20)),
        ("vol_ma20", sma(&volume, 20)),
        ("cmf", cmf(&high, &low, &close, &volume, 20)),
        ("mfi", mfi(&high, &low, &close, &volume, 14)),
        ("psar", psar(&high, &low)),
        ("ad_line", ad_line(&high, &low, &close, &volume)),
    ];

    let mut columns = Map::new();
    columns.insert(
        "date".to_string(),
        Value::Array(records.iter().map(|r| json!(date_out(r))).collect()),
    );
    let mut cleaned: Vec<(&str, Vec<Value>)> = Vec::with_capacity(cols.len());
    for (name, series) in cols.drain(..) {
        let c = clean(&series);
        columns.insert(name.to_string(), Value::Array(c.clone()));
        cleaned.push((name, c));
    }

    let latest_names = [
        "sma20", "sma50", "sma200", "ema9", "ema21", "rsi", "atr", "macd_0", "macd_1",
        "macd_2", "stoch_0", "stoch_1", "obv", "vwap", "vol_ma20", "cmf", "mfi", "psar",
        "ad_line",
    ];
    let mut latest = Map::new();
    for name in latest_names {
        if let Some((_, c)) = cleaned.iter().find(|(n, _)| *n == name) {
            let v = c
                .iter()
                .rev()
                .find(|v| !v.is_null())
                .cloned()
                .unwrap_or(Value::Null);
            latest.insert(name.to_string(), v);
        }
    }
    let change_pct = if close.len() >= 2 && close[close.len() - 2] != 0.0 {
        let raw = (close[close.len() - 1] - close[close.len() - 2]) / close[close.len() - 2] * 100.0;
        if raw.is_finite() {
            json!((raw * 100.0).round_ties_even() / 100.0)
        } else {
            Value::Null
        }
    } else {
        Value::Null
    };
    latest.insert("change_pct".to_string(), change_pct);

    json!({"columns": Value::Object(columns), "latest": Value::Object(latest)})
}
