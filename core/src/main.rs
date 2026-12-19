//! trading-core: the Rust edge of trading-suite.
//!
//! One small binary in front of the Python API:
//!   - serves the vanilla frontend (frontend-native/) on :5173, same origin
//!     as the API, so there is no second static server and no CORS hop;
//!   - proxies every /api/* request to the Python backend (:8000), which
//!     stays the only place that fetches data or runs the plan rule chain;
//!   - answers the two hot default reads (GET /api/plan, GET /api/scanner)
//!     straight from the persisted computed payloads in backend/data/cache/
//!     cache.db (the computed:stable:* rows Python stamps), falling back to
//!     the proxy on any miss, any query variant, or a payload past its TTL;
//!   - computes the indicator bundle for the chart endpoint
//!     (POST /internal/indicators); Python falls back to pandas on error.
//!
//! Failure rule everywhere: Rust degrades to the Python path, never to an
//! error of its own invention. If this binary is down entirely, the runner's
//! TS_FRONTEND=python fallback serves the pages the old way.

use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use axum::body::Bytes;
use axum::extract::{Request, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::Router;
use chrono::{Datelike, Duration, FixedOffset, TimeZone, Timelike};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};
use tower::ServiceExt;
use tower_http::compression::CompressionLayer;
use tower_http::services::ServeDir;

use trading_core::indicators;

#[derive(Clone)]
struct AppState {
    frontend_dir: String,
    python_api: String,
    cache_db: String,
    plan_ttl_seconds: i64,
    http: reqwest::Client,
    db: Arc<Mutex<Option<Connection>>>,
}

fn env_or(key: &str, default: &str) -> String {
    std::env::var(key).ok().filter(|v| !v.is_empty()).unwrap_or_else(|| default.to_string())
}

fn main() {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .expect("tokio runtime");
    runtime.block_on(async {
        if let Err(e) = run().await {
            eprintln!("trading-core fatal: {e:#}");
            std::process::exit(1);
        }
    });
}

async fn run() -> anyhow::Result<()> {
    let bind = env_or("BIND", "127.0.0.1");
    let port: u16 = env_or("PORT", "5173").parse()?;
    let frontend_dir = env_or("FRONTEND_DIR", "frontend-native");
    let state = AppState {
        frontend_dir: frontend_dir.clone(),
        python_api: env_or("PYTHON_API", "http://127.0.0.1:8000").trim_end_matches('/').to_string(),
        cache_db: env_or("CACHE_DB", "backend/data/cache/cache.db"),
        plan_ttl_seconds: env_or("PLAN_CACHE_TTL_SECONDS", "691200").parse().unwrap_or(691200),
        http: reqwest::Client::builder().build()?,
        db: Arc::new(Mutex::new(None)),
    };

    let app = Router::new()
        .route("/healthz", get(healthz))
        .route("/internal/indicators", post(indicator_handler))
        .route("/api/plan", get(plan_fast))
        .route("/api/scanner", get(scanner_fast))
        .route("/api/{*rest}", any(proxy))
        .fallback(static_fallback)
        .layer(CompressionLayer::new())
        .with_state(state);

    let addr: SocketAddr = format!("{bind}:{port}").parse()?;
    let listener = tokio::net::TcpListener::bind(addr).await?;
    eprintln!("trading-core listening on http://{addr} (frontend: {frontend_dir})");
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;
    Ok(())
}

/// Static files via ServeDir; a miss gets the styled 404 page with a real
/// 404 status (ServeDir's own fallback file would answer 200).
async fn static_fallback(State(s): State<AppState>, req: Request) -> Response {
    let resp = ServeDir::new(&s.frontend_dir).oneshot(req).await;
    match resp {
        Ok(r) if r.status() != StatusCode::NOT_FOUND => r.into_response(),
        _ => match tokio::fs::read(format!("{}/404.html", s.frontend_dir)).await {
            Ok(bytes) => (StatusCode::NOT_FOUND, [(header::CONTENT_TYPE, "text/html; charset=utf-8")], bytes).into_response(),
            Err(_) => (StatusCode::NOT_FOUND, "not found").into_response(),
        },
    }
}

async fn healthz(State(s): State<AppState>) -> Response {
    let python_up = s
        .http
        .get(format!("{}/api/health", s.python_api))
        .timeout(std::time::Duration::from_millis(700))
        .send()
        .await
        .map(|r| r.status().is_success())
        .unwrap_or(false);
    axum::Json(json!({"status": "ok", "python": python_up})).into_response()
}

/// Indicator kernel for the Python market history route. Same request and
/// response shapes as app.indicators.compute_indicators.
async fn indicator_handler(body: Bytes) -> Response {
    let parsed: Value = match serde_json::from_slice(&body) {
        Ok(v) => v,
        Err(_) => {
            return (StatusCode::BAD_REQUEST, axum::Json(json!({"detail": "invalid JSON"})))
                .into_response()
        }
    };
    let history = parsed.get("history").and_then(Value::as_array);
    let Some(history) = history else {
        return (StatusCode::UNPROCESSABLE_ENTITY, axum::Json(json!({"detail": "history array required"})))
            .into_response();
    };
    if history.len() > 200_000 {
        return (StatusCode::UNPROCESSABLE_ENTITY, axum::Json(json!({"detail": "history too large"})))
            .into_response();
    }
    axum::Json(indicators::compute_bundle(history)).into_response()
}

fn is_default_request(req: &Request) -> bool {
    req.uri().query().is_none_or(|q| q.is_empty())
}

/// Byte span of the payload object inside a computed_cache row
/// ({"saved_at": <epoch>, "payload": {...}}), plus the stamp.
/// Serving the stored bytes verbatim keeps every float bit-identical to what
/// Python persisted — a parse-and-reserialise round trip drifts last-ulp
/// reprs, and there is no reason to pay either cost on the hot path.
fn raw_payload_span(text: &str) -> Option<(usize, usize, f64)> {
    let saved_at = text.find("\"saved_at\"")?;
    let after = &text[saved_at + 10..];
    let num_start = after.find(':')? + 1;
    let num_end = after[num_start..]
        .find([',', '}'])
        .map(|i| i + num_start)
        .unwrap_or(after.len());
    let stamp: f64 = after[num_start..num_end].trim().parse().ok()?;

    let payload_at = text.find("\"payload\"")?;
    let rest = &text[payload_at + 9..];
    let open_rel = rest.find('{')?;
    let start = payload_at + 9 + open_rel;
    let bytes = text.as_bytes();
    let mut depth = 0i32;
    let mut in_str = false;
    let mut esc = false;
    let mut i = start;
    while i < bytes.len() {
        let b = bytes[i];
        if in_str {
            if esc {
                esc = false;
            } else if b == b'\\' {
                esc = true;
            } else if b == b'"' {
                in_str = false;
            }
        } else if b == b'"' {
            in_str = true;
        } else if b == b'{' {
            depth += 1;
        } else if b == b'}' {
            depth -= 1;
            if depth == 0 {
                return Some((start, i + 1, stamp));
            }
        }
        i += 1;
    }
    None
}

/// (row text, payload byte span) of the newest stable stamp within TTL.
fn read_stable_raw(state: &AppState, namespace: &str) -> Option<(String, usize, usize)> {
    let mut guard = state.db.lock().ok()?;
    if guard.is_none() {
        let conn = Connection::open_with_flags(&state.cache_db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
        let _ = conn.busy_timeout(std::time::Duration::from_millis(2000));
        *guard = Some(conn);
    }
    let conn = guard.as_ref().unwrap();
    let prefix = format!("computed:stable:{namespace}:");
    let mut stmt = conn
        .prepare(
            "SELECT value FROM kv_cache WHERE substr(key, 1, ?) = ?              ORDER BY fetched_at DESC LIMIT 1",
        )
        .ok()?;
    let row = stmt
        .query_row(rusqlite::params![prefix.len(), prefix], |r| r.get::<_, String>(0))
        .ok()?;
    let (start, end, stamp) = raw_payload_span(&row)?;
    let now = SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs_f64();
    if now - stamp > state.plan_ttl_seconds as f64 {
        return None; // past the persisted TTL: let Python recompute and re-stamp
    }
    Some((row, start, end))
}

/// Parse-based fallback for the scanner when the stored payload already
/// carries a freshness key (it should not — Python stamps pre-merge).
fn read_stable_value(state: &AppState, namespace: &str) -> Option<Value> {
    let (text, start, end) = read_stable_raw(state, namespace)?;
    serde_json::from_str(&text[start..end]).ok()
}

fn served_by(value: Value) -> Response {
    let mut headers = HeaderMap::new();
    headers.insert("x-ts-served-by", "rust-core".parse().unwrap());
    (headers, axum::Json(value)).into_response()
}

fn served_raw(body: Vec<u8>) -> Response {
    let mut headers = HeaderMap::new();
    headers.insert("x-ts-served-by", "rust-core".parse().unwrap());
    headers.insert(header::CONTENT_TYPE, "application/json".parse().unwrap());
    (headers, body).into_response()
}

async fn plan_fast(State(s): State<AppState>, req: Request) -> Response {
    if is_default_request(&req) {
        if let Some((text, start, end)) = read_stable_raw(&s, "plan") {
            return served_raw(text[start..end].as_bytes().to_vec());
        }
    }
    proxy(State(s), req).await
}

async fn scanner_fast(State(s): State<AppState>, req: Request) -> Response {
    if is_default_request(&req) {
        if let Some((text, start, end)) = read_stable_raw(&s, "scan") {
            let payload = &text[start..end];
            // Freshness is the wall clock's field; Python merges it per
            // request and never persists it. Mirror that here: same WIB
            // session rule as app/plan/bars.py (16:02 final, weekday walk-back,
            // 4-day budget), recomputed on every request. Splice it into the
            // stored bytes so every other float stays bit-identical.
            if !payload.contains("\"freshness\"") {
                if let Some(bars_session) = top_level_as_of(payload) {
                    let fresh = freshness(&bars_session).to_string();
                    let mut body = Vec::with_capacity(payload.len() + fresh.len() + 16);
                    body.extend_from_slice(&payload.as_bytes()[..payload.len() - 1]);
                    body.extend_from_slice(format!(",\"freshness\":{fresh}}}").as_bytes());
                    return served_raw(body);
                }
            }
            if let Some(mut payload_value) = read_stable_value(&s, "scan") {
                if let Some(obj) = payload_value.as_object_mut() {
                    let bars_session =
                        obj.get("as_of").and_then(Value::as_str).unwrap_or("").to_string();
                    obj.insert("freshness".to_string(), freshness(&bars_session));
                }
                return served_by(payload_value);
            }
        }
    }
    proxy(State(s), req).await
}

/// Top-level as_of string value via a depth-1 scan (no full parse).
fn top_level_as_of(payload: &str) -> Option<String> {
    let b = payload.as_bytes();
    let mut depth = 0i32;
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'{' | b'[' => depth += 1,
            b'}' | b']' => depth -= 1,
            b'"' => {
                let start = i + 1;
                let mut j = start;
                let mut esc = false;
                while j < b.len() {
                    if esc {
                        esc = false;
                    } else if b[j] == b'\\' {
                        esc = true;
                    } else if b[j] == b'"' {
                        break;
                    }
                    j += 1;
                }
                if depth == 1 && &payload[start..j] == "as_of" {
                    let mut k = j + 1;
                    while k < b.len() && matches!(b[k], b':' | b' ' | b'\t') {
                        k += 1;
                    }
                    if b.get(k) != Some(&b'"') {
                        return None;
                    }
                    let vstart = k + 1;
                    let mut m = vstart;
                    let mut vesc = false;
                    while m < b.len() {
                        if vesc {
                            vesc = false;
                        } else if b[m] == b'\\' {
                            vesc = true;
                        } else if b[m] == b'"' {
                            break;
                        }
                        m += 1;
                    }
                    return Some(payload[vstart..m].to_string());
                }
                i = j;
            }
            _ => {}
        }
        i += 1;
    }
    None
}

fn freshness(bars_session: &str) -> Value {
    let wib = FixedOffset::east_opt(7 * 3600).expect("fixed offset");
    let now_secs = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0);
    let now = wib.timestamp_opt(now_secs, 0).single().unwrap_or_else(|| wib.timestamp_opt(0, 0).unwrap());
    let mut expected = now.date_naive();
    if (now.hour(), now.minute(), now.second()) < (16, 2, 0) {
        expected -= Duration::days(1);
    }
    while expected.weekday().num_days_from_monday() >= 5 {
        expected -= Duration::days(1);
    }
    let gap_days = match parse_date(bars_session) {
        Some(bars) => (expected - bars).num_days(),
        None => 0,
    };
    // Values mirror app/plan/bars.py: DATA_STALE_AFTER_DAYS = 4.
    json!({
        "bars_session": bars_session,
        "expected_session": expected.format("%Y-%m-%d").to_string(),
        "gap_days": gap_days,
        "budget_days": 4,
        "stale": gap_days > 4,
    })
}

fn parse_date(s: &str) -> Option<chrono::NaiveDate> {
    chrono::NaiveDate::parse_from_str(s.chars().take(10).collect::<String>().as_str(), "%Y-%m-%d").ok()
}

/// Forward anything not claimed above to the Python backend, byte for byte.
async fn proxy(State(s): State<AppState>, req: Request) -> Response {
    let (parts, body) = req.into_parts();
    let path = parts.uri.path_and_query().map(|p| p.as_str().to_string())
        .unwrap_or_else(|| parts.uri.path().to_string());
    let url = format!("{}{}", s.python_api, path);
    let mut builder = s.http.request(parts.method.clone(), &url);
    for (name, value) in parts.headers.iter() {
        if name == header::HOST || name == header::CONNECTION || name == header::CONTENT_LENGTH {
            continue;
        }
        builder = builder.header(name.as_str(), value.as_bytes());
    }
    let body_bytes = axum::body::to_bytes(body, 64 * 1024 * 1024).await.unwrap_or_default();
    if !body_bytes.is_empty() {
        builder = builder.body(body_bytes);
    }
    match builder.send().await {
        Ok(up) => {
            let status = StatusCode::from_u16(up.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
            let mut headers = HeaderMap::new();
            if let Some(ct) = up.headers().get(header::CONTENT_TYPE) {
                headers.insert(header::CONTENT_TYPE, ct.clone());
            }
            match up.bytes().await {
                Ok(bytes) => (status, headers, bytes).into_response(),
                Err(_) => gateway_error("python backend response unreadable"),
            }
        }
        Err(e) => gateway_error(&format!("python backend unavailable: {e}")),
    }
}

fn gateway_error(msg: &str) -> Response {
    (StatusCode::BAD_GATEWAY, axum::Json(json!({"detail": msg}))).into_response()
}

