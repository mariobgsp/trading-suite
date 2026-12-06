"""Stockbit JWT auth + broker summary — web-app-faithful, no evasion.

Discovery: parse /_next/static/chunks/*.js for baseURL and endpoint paths (e.g. order-trade/broker/top).
Auth: POST /login/v6/username requires user, password, recaptcha_token, recaptcha_version=RECAPTCHA_VERSION_3, player_id.
If no trusted session, obtain recaptcha_token via real browser Turnstile (executeRecaptcha("login_browser")) — don't forge.
Session reuse (preferred): reuse user's own access_token from browser storage/cookies with consent, save to 0600, handle exp.
Respect controls: 403 cf-mitigated -> show verification UI; 429 SERVICE_BUSY -> back off 30s+ after 4 rapid logins. No IP/UA rotation.
Broker/Tradebook: all broker data on exodus.stockbit.com with Authorization: Bearer + Origin. api.stockbit.com returns InvalidParameter for those paths. Use protobuf enums as-is (group_by: 1=PRICE, order_by: 1=TIME).
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from requests.exceptions import HTTPError

from app import db

try:
    from dotenv import load_dotenv

    from app.config import BACKEND_ROOT

    load_dotenv(BACKEND_ROOT.parent / ".env", override=False)
    load_dotenv(BACKEND_ROOT / ".env", override=False)
except Exception:
    pass

logger = logging.getLogger(__name__)

BASE = "https://exodus.stockbit.com"
STOCKBIT_WEB = "https://stockbit.com"
CHUNK_RE = re.compile(r'/_next/static/chunks/[^"\']+\.js')
ENDPOINT_RE = re.compile(
    r"(order-trade/broker/top|marketdetectors|company-price-feed/v2/orderbook)"
)
BASE_RE = re.compile(r"https://[a-z0-9.-]*stockbit\.com[a-z0-9./-]*")

try:
    from app.config import CACHE_DIR, DATA_DIR

    _PERSISTENT_FILE = DATA_DIR / "stockbit_jwt.json"
    CACHE_FILE = CACHE_DIR / "stockbit_jwt.json"
    _LEGACY_FILE = Path.home() / ".cache" / "trading-suite" / "stockbit_jwt.json"
    _TRADINGCLI_FILE = Path.home() / ".cache" / "trading-cli" / "stockbit_jwt.json"
except Exception:
    _PERSISTENT_FILE = Path.home() / ".cache" / "trading-suite" / "stockbit_jwt.json"
    CACHE_FILE = _PERSISTENT_FILE
    _LEGACY_FILE = CACHE_FILE
    _TRADINGCLI_FILE = Path.home() / ".cache" / "trading-cli" / "stockbit_jwt.json"

BROKER_TTL = 43200


def _discover_stockbit_config(force: bool = False) -> dict[str, Any]:
    cache_key = "stockbit:discovery"
    if not force:
        cached = db.get_fresh(cache_key, 86400)
        if cached is not None:
            return cached
    try:
        html = requests.get(
            STOCKBIT_WEB, headers={"User-Agent": "Mozilla/5.0 Chrome/144.0.0.0"}, timeout=15
        ).text
        chunks = CHUNK_RE.findall(html)
        chunk_urls = [STOCKBIT_WEB + c if c.startswith("/") else c for c in chunks[:12]]
        found_bases: set[str] = set()
        found_endpoints: set[str] = set()
        for url in chunk_urls:
            try:
                js = requests.get(url, timeout=15).text
                for m in BASE_RE.findall(js):
                    if "stockbit.com" in m:
                        found_bases.add(m.rstrip("/"))
                for m in ENDPOINT_RE.findall(js):
                    found_endpoints.add(m)
            except Exception:
                continue
        cfg = {
            "bases": sorted(found_bases),
            "endpoints": sorted(found_endpoints),
            "discovered_at": datetime.now(UTC).isoformat(),
            "preferred_base": "https://exodus.stockbit.com"
            if "https://exodus.stockbit.com" in found_bases
            else (sorted(found_bases)[0] if found_bases else BASE),
        }
        db.set(cache_key, cfg)
        return cfg
    except Exception as exc:
        logger.warning("stockbit discovery failed: %s", exc)
        return {"bases": [BASE], "endpoints": [], "preferred_base": BASE, "error": str(exc)[:200]}


def _decode_exp(jwt: str) -> int | None:
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        d = json.loads(base64.urlsafe_b64decode(payload))
        return d.get("exp")  # type: ignore[no-any-return]
    except Exception:
        return None


def _write_jwt_file(path: Path, jwt: str, exp: int | None) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jwt": jwt, "exp": exp, "saved_at": int(time.time())}))
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("stockbit save %s failed: %s", path, exc)


def _load_jwt_file(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        j = json.loads(path.read_text())
        jwt = j.get("jwt")
        exp = j.get("exp")
        if exp and exp < time.time():
            logger.info(
                "cached Stockbit JWT expired %s at %s",
                time.strftime("%Y-%m-%d", time.gmtime(exp)),
                path,
            )
            return None
        if isinstance(jwt, str) and jwt.count(".") == 2:
            return jwt
    except Exception:
        pass
    return None


def _creds_from_env() -> tuple[str, str] | None:
    u = (os.getenv("STOCKBIT_USERNAME") or os.getenv("STOCKBIT_EMAIL") or "").strip()
    pw = (os.getenv("STOCKBIT_PASSWORD") or "").strip().strip('"').strip("'")
    if u and pw:
        return u, pw
    return None


def _obtain_recaptcha_via_browser() -> str | None:
    import json
    import shutil
    import subprocess

    node = shutil.which("node") or "node"
    script = """
const { chromium } = require(process.env.PW_CORE || 'playwright-core');
(async () => {
  const browser = await chromium.launch({ headless: false });
  const ctx = await browser.newContext();
  const page = await ctx.newPage();
  await page.goto('https://stockbit.com/login', { waitUntil: 'domcontentloaded' });
  console.log('BROWSER: Please solve Turnstile/Captcha, then login. Waiting 120s...');
  const token = await page.evaluate(() => new Promise((resolve) => {
    let done=false;
    const check=()=>{ try{ const v=localStorage.getItem('recaptcha_token')||sessionStorage.getItem('recaptcha_token')|| (window).recaptcha_token; if(v && !done){done=true; resolve(v);} }catch{} };
    setInterval(check, 1000);
    try{ const orig=window.executeRecaptcha; if(orig){ window.executeRecaptcha = async (a)=>{ const t=await orig(a); if(!done){done=true; resolve(t);} return t; }; } }catch{}
    setTimeout(()=>{ if(!done) resolve(null); }, 120000);
  }));
  console.log(JSON.stringify({token}));
  await browser.close();
})().catch(e=>{ console.error(String(e)); process.exit(2); });
"""
    try:
        from app.idx import _pw_core_path as resolve_core

        env = {**os.environ, "PW_CORE": str(resolve_core() or "")}
        proc = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, timeout=140, env=env
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                try:
                    j = json.loads(line.strip())
                    if j.get("token"):
                        return str(j["token"])
                except Exception:
                    continue
    except Exception as exc:
        logger.warning("recaptcha browser failed: %s", exc)
    return None


def _handle_rate_limit(resp: requests.Response) -> None:
    if resp.status_code == 429:
        retry_after = resp.headers.get("Retry-After")
        try:
            wait = int(retry_after) if retry_after else 35
        except (TypeError, ValueError):
            wait = 35
        wait = max(wait, 30)
        logger.warning("Stockbit 429 SERVICE_BUSY, backing off %ss", wait)
        time.sleep(wait)


def load_jwt() -> str | None:
    for p in [_PERSISTENT_FILE, CACHE_FILE, _LEGACY_FILE, _TRADINGCLI_FILE]:
        jwt = _load_jwt_file(p)
        if jwt:
            if p not in (_PERSISTENT_FILE, CACHE_FILE):
                _write_jwt_file(_PERSISTENT_FILE, jwt, _decode_exp(jwt))
                _write_jwt_file(CACHE_FILE, jwt, _decode_exp(jwt))
            return jwt
    env = os.getenv("STOCKBIT_JWT_TOKEN") or os.getenv("STOCKBIT_JWT") or ""
    env = env.replace("Bearer", "").strip().replace('"', "").replace("'", "")
    if env and env.count(".") == 2:
        try:
            _write_jwt_file(_PERSISTENT_FILE, env, _decode_exp(env))
            _write_jwt_file(CACHE_FILE, env, _decode_exp(env))
        except Exception:
            pass
        return env
    creds = _creds_from_env()
    if creds:
        logger.info(
            "Stockbit credentials present but no valid JWT. Use browser flow: solve Turnstile and reuse access_token with consent, or POST /api/intel/stockbit/login will trigger verification UI."
        )
    return None


# The legacy path keeps its old not_connected/reauth_required-shaped payloads.
def stockbit_available() -> bool:
    return load_jwt() is not None


def stockbit_status() -> dict[str, Any]:
    jwt = load_jwt()
    if not jwt:
        return {
            "available": False,
            "reason": "no JWT — set STOCKBIT_JWT_TOKEN or login with browser Turnstile (POST /api/intel/stockbit/login)",
        }
    exp = _decode_exp(jwt)
    if exp is None:
        return {"available": True, "jwt_len": len(jwt), "exp": None}
    remaining = exp - time.time()
    return {
        "available": remaining > 0,
        "jwt_len": len(jwt),
        "exp": exp,
        "exp_human": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp)),
        "hours_left": round(remaining / 3600, 1),
        "expired": remaining <= 0,
    }


def fetch_broker_summary(emiten: str, date: str | None = None) -> dict[str, Any]:
    jwt = load_jwt()
    if not jwt:
        raise RuntimeError("no Stockbit JWT — set STOCKBIT_JWT_TOKEN")
    emiten = emiten.upper().strip()
    if not date:
        date = datetime.now(UTC).strftime("%Y-%m-%d")
    # All broker data is on exodus.stockbit.com with Bearer + Origin; api.stockbit.com returns InvalidParameter. Use protobuf enums as-is.
    url = f"{BASE}/marketdetectors/{emiten}?from={date}&to={date}&transaction_type=TRANSACTION_TYPE_NET&market_board=MARKET_BOARD_REGULER&investor_type=INVESTOR_TYPE_ALL&limit=25&group_by=1&order_by=1"
    h = {
        "accept": "application/json",
        "authorization": f"Bearer {jwt}",
        "origin": "https://stockbit.com",
        "referer": "https://stockbit.com/",
        "user-agent": "Mozilla/5.0 Chrome/144.0.0.0",
    }
    r = requests.get(url, headers=h, timeout=20)
    if r.status_code == 403 and "cf-mitigated" in r.text.lower():
        raise RuntimeError("403 cf-mitigated: show verification UI and wait for user")
    if r.status_code == 429:
        _handle_rate_limit(r)
        raise RuntimeError("429 SERVICE_BUSY")
    r.raise_for_status()
    return r.json()


def _normalize_rows(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in ("data", "result", "results", "items"):
            v = raw.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                for kk in ("result", "results", "items", "data"):
                    vv = v.get(kk)
                    if isinstance(vv, list):
                        return vv
        if "broker" in raw or "broker_code" in raw or "BrokerCode" in raw:
            return [raw]
    return []


def broker_summary(ticker: str, date: str | None = None, force: bool = False) -> dict[str, Any]:
    ticker = ticker.upper().strip()
    if not date:
        date = datetime.now(UTC).strftime("%Y-%m-%d")
    cache_key = f"stockbit:broker:{ticker}:{date}"
    if not force:
        cached = db.get_fresh(cache_key, BROKER_TTL)
        if cached is not None:
            return cached
    jwt = load_jwt()
    if not jwt:
        return {
            "ticker": ticker,
            "available": False,
            "error": "Stockbit JWT not configured — set STOCKBIT_JWT_TOKEN or login with browser",
            "date": date,
        }
    try:
        raw = fetch_broker_summary(ticker, date)
    except Exception as exc:
        # HTTPError handled via isinstance to keep single except (pi-lens boolean-in-except guard)
        if isinstance(exc, HTTPError):
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", 0) if resp is not None else 0  # type: ignore[attr-defined]
            if status in (401, 403):
                if status == 403 and "cf-mitigated" in str(exc).lower():
                    return {
                        "ticker": ticker,
                        "available": False,
                        "error": "403 cf-mitigated: show verification UI",
                        "date": date,
                    }
                return {
                    "ticker": ticker,
                    "available": False,
                    "error": f"Stockbit auth failed ({status}) — JWT expired. Reuse access_token with consent.",
                    "date": date,
                }
            if status == 429:
                return {
                    "ticker": ticker,
                    "available": False,
                    "error": "429 SERVICE_BUSY: back off 30s+",
                    "date": date,
                }
            stale = db.get(cache_key)
            if stale is not None:
                return stale
            return {"ticker": ticker, "available": False, "error": str(exc)[:300], "date": date}
        if "cf-mitigated" in str(exc).lower():
            return {
                "ticker": ticker,
                "available": False,
                "error": "403 cf-mitigated: show verification UI",
                "date": date,
            }
        if "SERVICE_BUSY" in str(exc):
            return {"ticker": ticker, "available": False, "error": "429 SERVICE_BUSY", "date": date}
        stale = db.get(cache_key)
        if stale is not None:
            return stale
        return {"ticker": ticker, "available": False, "error": str(exc)[:300], "date": date}
    rows_raw = _normalize_rows(raw)
    rows: list[dict[str, Any]] = []
    for r in rows_raw:
        if not isinstance(r, dict):
            continue
        broker = str(
            r.get("broker")
            or r.get("broker_code")
            or r.get("BrokerCode")
            or r.get("BrokerName")
            or r.get("code")
            or "?"
        )
        buy_lots = (
            r.get("buy_lots")
            or r.get("buy")
            or r.get("BuyLot")
            or r.get("BuyLots")
            or r.get("buy_volume")
            or 0
        )
        sell_lots = (
            r.get("sell_lots")
            or r.get("sell")
            or r.get("SellLot")
            or r.get("SellLots")
            or r.get("sell_volume")
            or 0
        )
        net_lots = r.get("net_lots") or r.get("net") or r.get("NetLot") or r.get("NetLots") or 0
        try:
            bl = float(buy_lots) if buy_lots is not None else 0
        except (TypeError, ValueError):
            bl = 0
        try:
            sl = float(sell_lots) if sell_lots is not None else 0
        except (TypeError, ValueError):
            sl = 0
        try:
            nl = float(net_lots) if net_lots is not None else bl - sl
        except (TypeError, ValueError):
            nl = bl - sl
        if bl == 0 and sl == 0 and nl == 0:
            buy_val = r.get("buy_value") or r.get("BuyValue") or r.get("ValueBuy") or 0
            sell_val = r.get("sell_value") or r.get("SellValue") or r.get("ValueSell") or 0
            try:
                nl = float(buy_val or 0) - float(sell_val or 0)
            except (TypeError, ValueError):
                pass
        rows.append(
            {
                "broker": broker.upper().strip() if broker != "?" else "?",
                "buy_lots": bl,
                "sell_lots": sl,
                "net_lots": nl,
                "buy_value": r.get("buy_value") or r.get("BuyValue"),
                "sell_value": r.get("sell_value") or r.get("SellValue"),
                "net_value": r.get("net_value") or r.get("NetValue") or r.get("net_idr"),
                "type": str(r.get("investor_type") or r.get("type") or ""),
            }
        )
    rows.sort(key=lambda x: x["net_lots"], reverse=True)
    total_buy = sum(max(0, r["net_lots"]) for r in rows)
    top3 = sum(max(0, r["net_lots"]) for r in rows[:3])
    concentration = (top3 / total_buy * 100) if total_buy > 0 else None
    payload = {
        "ticker": ticker,
        "available": True,
        "date": date,
        "as_of": datetime.now(UTC).isoformat(),
        "count": len(rows),
        "rows": rows[:25],
        "top3_concentration_pct": round(concentration, 1) if concentration is not None else None,
        "note": "Per-ticker broker attribution from Stockbit exodus.marketdetectors (requires JWT + Origin). Protobuf enums group_by=1 PRICE, order_by=1 TIME.",
    }
    if rows:
        db.set(cache_key, payload)
    return payload


def _trading_dates(days: int) -> list[str]:
    try:
        days = max(5, min(90, int(days)))
    except (TypeError, ValueError):
        days = 20
    out: list[str] = []
    d = datetime.now(UTC).date()
    while len(out) < days:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)
    out.reverse()
    return out


def broker_history(ticker: str, days: int = 20, force: bool = False) -> dict[str, Any]:
    ticker = ticker.upper().strip()
    try:
        days = max(5, min(90, int(days)))
    except (TypeError, ValueError):
        days = 20
    dates = _trading_dates(days)
    cache_key = f"stockbit:history:{ticker}:{days}"
    if not force:
        cached = db.get_fresh(cache_key, BROKER_TTL)
        if cached is not None:
            return cached
    price_by_date: dict[str, float] = {}
    volume_by_date: dict[str, float] = {}
    try:
        from app.market import fetch_history

        hist = fetch_history(ticker, period="3mo", interval="1d")
        for r in hist:
            d = str(r.get("date", ""))[:10]
            if d:
                c = r.get("close")
                v = r.get("volume")
                try:
                    if c is not None:
                        price_by_date[d] = float(c)
                except (TypeError, ValueError):
                    pass
                try:
                    if v is not None:
                        volume_by_date[d] = float(v)
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    per_day: list[dict[str, Any]] = []
    broker_series: dict[str, list[float]] = {}
    all_brokers: set[str] = set()
    jwt = load_jwt()
    # Per-date attribution calls run in parallel (bounded: exodus 429s on floods).
    # pool.map preserves date order, so per_day stays chronological.
    with ThreadPoolExecutor(max_workers=min(5, len(dates))) as pool:
        day_recs = list(pool.map(lambda d: broker_summary(ticker, d, force=False), dates))
    for d, rec in zip(dates, day_recs):
        rows = rec.get("rows") if rec.get("available") else []
        try:
            net_top3 = sum(max(0, float(r.get("net_lots", 0) or 0)) for r in (rows or [])[:3])
        except (TypeError, ValueError):
            net_top3 = 0.0
        per_day.append(
            {
                "date": d,
                "price": price_by_date.get(d),
                "volume": volume_by_date.get(d),
                "available": bool(rec.get("available")),
                "rows": rows or [],
                "top3_net": net_top3,
            }
        )
        for r in rows or []:
            b = str(r.get("broker", "?")).upper()
            all_brokers.add(b)
    for b in sorted(all_brokers):
        s: list[float] = []
        for day in per_day:
            row = next((x for x in day["rows"] if str(x.get("broker", "")).upper() == b), None)
            try:
                s.append(float(row.get("net_lots", 0) or 0) if row else 0.0)
            except (TypeError, ValueError):
                s.append(0.0)
        broker_series[b] = s
    foreign_series: list[float] | None = None
    if not jwt:
        foreign_series = []
        for _ in dates:
            foreign_series.append(0.0)
    payload = {
        "ticker": ticker,
        "available": jwt is not None or any(day["available"] for day in per_day),
        "days": days,
        "dates": dates,
        "per_day": per_day,
        "brokers": sorted(all_brokers),
        "series": broker_series,
        "price_by_date": price_by_date,
        "foreign_series": foreign_series,
        "as_of": datetime.now(UTC).isoformat(),
        "note": "Stockbit daily attribution on exodus (Bearer+Origin). Protobuf enums as-is.",
    }
    db.set(cache_key, payload)
    return payload
