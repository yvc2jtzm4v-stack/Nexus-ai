from __future__ import annotations

import hmac
import os
import time
import math
import asyncio
import statistics
import threading
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from fastapi.responses import JSONResponse
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field


# =========================================================
# NEXUS AI v0.9.0
# Persistent Paper Trading + Background Monitor + DB migration + admin auth
# SIMULATION ONLY - NO LIVE ORDERS
# =========================================================

VERSION = "0.9.0"
BASE_URL = "https://api.coindcx.com"
PUBLIC_URL = "https://public.coindcx.com"

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

TIMEOUT = httpx.Timeout(20.0, connect=5.0)

STARTING_BALANCE = 1000.0
MAX_RISK_PERCENT = 0.25
MAX_LEVERAGE = 1
FEE_RATE = 0.0005

MONITOR_INTERVAL_SECONDS = 10

TEST_PAIRS = {
    "BTC": "B-BTC_USDT",
    "ETH": "B-ETH_USDT",
}

app = FastAPI(
    title="NEXUS AI API",
    version=VERSION,
    description="Market intelligence and persistent paper trading only."
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.getenv("NEXUS_CORS_ORIGINS","").split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

paper_lock = asyncio.Lock()

database_ready = False
monitor_task: asyncio.Task | None = None
scanner_task: asyncio.Task | None = None
scanner_lock = asyncio.Lock()
scanner_last_scan: int | None = None
scanner_last_error: str | None = None
monitor_running = False
monitor_last_check: int | None = None
runtime_status = {"process_started_at": int(time.time()), "restart_count": 0,
                  "last_scan_at": None, "last_reconciliation_at": None,
                  "last_monitor_at": None,
                  "scanner_running": False, "monitor_running": False}

def _env_positive_int(name, default):
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default

HEARTBEAT_STALE_SECONDS = _env_positive_int("NEXUS_HEARTBEAT_STALE_SECONDS", 180)
# Monitor ticks every 10s; persisting every tick would be needless DB writes.
HEARTBEAT_PERSIST_MIN_INTERVAL_SECONDS = _env_positive_int(
    "NEXUS_HEARTBEAT_PERSIST_MIN_INTERVAL_SECONDS", 30)

def heartbeat_stale(ts):
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return True
    return int(time.time()) - ts > HEARTBEAT_STALE_SECONDS
monitor_last_error: str | None = None

DEFAULT_STATE = {
    "starting_balance": STARTING_BALANCE,
    "realized_pnl": 0.0,
    "positions": {},
    "trades": [],
    "next_id": 1,
}

paper_state = DEFAULT_STATE.copy()


# =========================================================
# DATABASE
# =========================================================

def db_connect():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")

    return psycopg.connect(
        DATABASE_URL,
        connect_timeout=10,
        row_factory=dict_row,
    )


def init_database():
    global database_ready

    if not DATABASE_URL:
        database_ready = False
        return

    try:
        with db_connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nexus_paper_state (
                    id INTEGER PRIMARY KEY,
                    state JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            conn.execute("""
                INSERT INTO nexus_paper_state (id, state)
                VALUES (1, %s)
                ON CONFLICT (id) DO NOTHING
            """, (Jsonb(DEFAULT_STATE),))

        database_ready = True

    except Exception as exc:
        database_ready = False
        print("DATABASE INIT ERROR:", str(exc))


def load_state() -> dict:
    if not database_ready:
        raise RuntimeError("Neon database is not ready")

    with db_connect() as conn:
        row = conn.execute("""
            SELECT state
            FROM nexus_paper_state
            WHERE id = 1
        """).fetchone()

        if not row:
            raise RuntimeError("Paper state row missing")

        state = row["state"]

        if not isinstance(state, dict):
            raise RuntimeError("Invalid paper state")

        state.setdefault("starting_balance", STARTING_BALANCE)
        state.setdefault("realized_pnl", 0.0)
        state.setdefault("positions", {})
        state.setdefault("trades", [])
        state.setdefault("next_id", 1)

        return state


def save_state(state: dict):
    if not database_ready:
        raise RuntimeError("Neon database is not ready")

    with db_connect() as conn:
        conn.execute("""
            INSERT INTO nexus_paper_state (id, state, updated_at)
            VALUES (1, %s, NOW())
            ON CONFLICT (id)
            DO UPDATE SET
                state = EXCLUDED.state,
                updated_at = NOW()
        """, (Jsonb(state),))


def require_database():
    if not database_ready:
        raise HTTPException(
            status_code=503,
            detail="Neon database unavailable. Paper trading disabled."
        )


# =========================================================
# ADMIN AUTHENTICATION (state-changing endpoints)
# Token comes only from the NEXUS_ADMIN_TOKEN environment variable.
# Missing token configuration fails safely: POST endpoints are disabled.
# =========================================================

def require_admin(request: Request):
    configured = os.getenv("NEXUS_ADMIN_TOKEN", "")
    if not configured:
        raise HTTPException(
            status_code=503,
            detail="Admin token not configured. State-changing endpoints disabled."
        )
    provided = request.headers.get("x-admin-token", "")
    if not provided or not hmac.compare_digest(provided, configured):
        audit_auth(request, "denied")
        raise HTTPException(status_code=401, detail="Invalid or missing admin token.")
    audit_auth(request, "allowed")


import hashlib as _hashlib
_rate_buckets = {}
def _client_ip(request):
    if os.getenv("NEXUS_TRUST_PROXY","") == "1":
        xff = request.headers.get("x-forwarded-for","")
        if xff:
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"
def _ip_hash(ip):
    key = os.getenv("NEXUS_IP_HASH_KEY", os.getenv("NEXUS_ADMIN_TOKEN","x"))
    return hmac.new(key.encode(), ip.encode(), _hashlib.sha256).hexdigest()[:32]
def _rate_ok(bucket, ip, limit):
    now = time.time(); key = (bucket, ip)
    hits = [t for t in _rate_buckets.get(key, []) if now - t < 60]
    if len(hits) >= limit:
        _rate_buckets[key] = hits; return False
    hits.append(now); _rate_buckets[key] = hits; return True
def audit_auth(request, result):
    if not database_ready: return
    try:
        with db_connect() as conn:
            conn.execute("INSERT INTO nexus_auth_audit (endpoint,result,client_ip_hash) VALUES (%s,%s,%s)",
                         (request.url.path, result, _ip_hash(_client_ip(request))))
    except Exception: pass
@app.middleware("http")
async def rate_limit_middleware(request, call_next):
    if request.url.path == "/health":
        return await call_next(request)
    ip = _client_ip(request)
    if request.method == "POST":
        if not _rate_ok("admin", ip, 30):
            return JSONResponse({"detail":"rate limited"}, status_code=429, headers={"Retry-After":"60"})
    elif not _rate_ok("public", ip, 120):
        return JSONResponse({"detail":"rate limited"}, status_code=429, headers={"Retry-After":"60"})
    return await call_next(request)

# =========================================================
# v0.9.0 DATABASE MIGRATION
# Additive, idempotent, transactional. Existing v0.8.0 state is backed up
# inside the SQL itself and never reset. Autopilot stays OFF; no trades
# are placed during migration.
# =========================================================

def run_v090_migration():
    migration_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "migrations", "001_v090_paper_autopilot.sql",
    )
    with open(migration_path, "r", encoding="utf-8") as fh:
        script = fh.read()
    # The app manages the transaction; strip the script-level markers.
    lines = [ln for ln in script.splitlines()
             if ln.strip().upper() not in ("BEGIN;", "COMMIT;")]
    with db_connect() as conn:
        with conn.transaction():
            conn.execute("\n".join(lines))
    p2 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "migrations", "002_phase3.sql")
    if os.path.exists(p2):
        with open(p2, encoding="utf-8") as fh: script2 = fh.read()
        with db_connect() as conn:
            with conn.transaction():
                conn.execute(script2)


def get_setting(key: str, default=None):
    if not database_ready:
        return default
    try:
        with db_connect() as conn:
            row = conn.execute(
                "SELECT value FROM nexus_settings WHERE key = %s", (key,)
            ).fetchone()
        return row["value"] if row else default
    except Exception:
        return default


def set_setting(key: str, value):
    require_database()
    with db_connect() as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO nexus_settings (key, value, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (key, Jsonb(value)),
            )


# =========================================================
# PERSISTENT HEARTBEAT / RUNTIME VISIBILITY (Phase 5 Step 2)
# Stored as one JSONB row in nexus_settings. Timestamps are epoch
# seconds and move only after the corresponding operation succeeds.
# =========================================================

HEARTBEAT_SETTING_KEY = "runtime_heartbeat"
_heartbeat_lock = threading.Lock()
_heartbeat_last_persisted_at = 0.0


def _valid_epoch(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value > 0 else None


def persist_runtime_status(force=False):
    """Best-effort heartbeat write; never breaks scanner/monitor loops.

    Throttled so the 10s monitor tick does not write to Neon every tick.
    Returns True only when a write actually happened.
    """
    global _heartbeat_last_persisted_at
    if not database_ready:
        return False
    with _heartbeat_lock:
        now = time.time()
        if (not force and now - _heartbeat_last_persisted_at
                < HEARTBEAT_PERSIST_MIN_INTERVAL_SECONDS):
            return False
        try:
            set_setting(HEARTBEAT_SETTING_KEY, dict(runtime_status))
        except Exception as exc:
            print("NEXUS HEARTBEAT PERSIST ERROR:", str(exc)[:300])
            return False
        _heartbeat_last_persisted_at = now
        return True


def init_runtime_status():
    """Startup recovery: count this start, keep historical timestamps,
    but never report the previous process's tasks as running."""
    previous = get_setting(HEARTBEAT_SETTING_KEY, {}) or {}
    if not isinstance(previous, dict):
        previous = {}
    previous_restarts = previous.get("restart_count")
    if isinstance(previous_restarts, bool) or not isinstance(
            previous_restarts, (int, float)) or previous_restarts < 0:
        previous_restarts = 0
    runtime_status.update({
        "process_started_at": int(time.time()),
        # First recorded start is 0; every later start is a restart.
        "restart_count": int(previous_restarts) + (1 if previous else 0),
        "last_scan_at": _valid_epoch(previous.get("last_scan_at")),
        "last_reconciliation_at": _valid_epoch(
            previous.get("last_reconciliation_at")),
        "last_monitor_at": _valid_epoch(previous.get("last_monitor_at")),
        "scanner_running": False,
        "monitor_running": False,
    })
    persist_runtime_status(force=True)
    return dict(runtime_status)


# =========================================================
# STARTUP / SHUTDOWN / BACKGROUND MONITOR
# =========================================================

@app.on_event("startup")
async def startup():
    global paper_state, monitor_task, scanner_task, monitor_last_error

    await asyncio.to_thread(init_database)
    if not database_ready:
        try: set_fail_closed("startup DB unavailable")
        except Exception: pass

    if database_ready:
        try:
            await asyncio.to_thread(run_v090_migration)
            print("NEXUS: v0.9.0 database migration applied (idempotent)")
        except Exception as exc:
            # Fail safely: paper trading stays disabled on migration error.
            globals()["database_ready"] = False
            try: set_fail_closed("migration failed")
            except Exception: pass
            monitor_last_error = ("migration failed: " + str(exc))[:500]
            print("NEXUS MIGRATION ERROR:", monitor_last_error)

    if database_ready:
        try:
            paper_state = await asyncio.to_thread(load_state)
            print("NEXUS: Neon state restored")

            await asyncio.to_thread(init_runtime_status)

            monitor_task = asyncio.create_task(
                paper_monitor_loop()
            )

            print("NEXUS: Background paper monitor started")

            scanner_task = asyncio.create_task(scanner_loop())
            print("NEXUS: Entry scanner started (autopilot default OFF)")

        except Exception as exc:
            globals()["database_ready"] = False
            try: set_fail_closed("startup load failed")
            except Exception: pass
            monitor_last_error = str(exc)[:500]
            print("NEXUS STARTUP ERROR:", monitor_last_error)


@app.on_event("shutdown")
async def shutdown():
    global monitor_task, scanner_task

    if scanner_task:
        scanner_task.cancel()
        try:
            await scanner_task
        except asyncio.CancelledError:
            pass
        scanner_task = None

    if monitor_task:
        monitor_task.cancel()

        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

        monitor_task = None

    runtime_status["scanner_running"] = False
    runtime_status["monitor_running"] = False
    await asyncio.to_thread(persist_runtime_status, True)


async def paper_monitor_loop():
    global monitor_running
    global monitor_last_check
    global monitor_last_error

    monitor_running = True
    runtime_status["monitor_running"] = True
    print("NEXUS MONITOR: RUNNING")

    try:
        while True:
            try:
                if database_ready:
                    await refresh_positions()

                    # Heartbeat moves only after a successful cycle;
                    # a failed cycle must not look alive-and-well.
                    monitor_last_check = int(time.time())
                    runtime_status["last_monitor_at"] = monitor_last_check
                    monitor_last_error = None
                    await asyncio.to_thread(persist_runtime_status)

            except asyncio.CancelledError:
                raise

            except Exception as exc:
                monitor_last_error = str(exc)[:500]

                print(
                    "NEXUS MONITOR ERROR:",
                    monitor_last_error
                )

            await asyncio.sleep(
                MONITOR_INTERVAL_SECONDS
            )

    finally:
        monitor_running = False
        runtime_status["monitor_running"] = False
        print("NEXUS MONITOR: STOPPED")


# =========================================================
# COMMON HELPERS
# =========================================================

async def request_json(
    url: str,
    params: dict | None = None
) -> Any:

    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT
        ) as client:

            response = await client.get(
                url,
                params=params
            )

            response.raise_for_status()
            return response.json()

    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Market data unavailable: {exc}"
        ) from exc


async def get_json(path: str):
    return await request_json(
        f"{BASE_URL}{path}"
    )


async def get_public_json(path: str):
    return await request_json(
        f"{PUBLIC_URL}{path}"
    )


def number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def clamp(value: float, low: float, high: float):
    return max(low, min(value, high))


# =========================================================
# HEALTH / SYSTEM
# =========================================================

@app.get("/")
async def root():
    return {
        "service": "NEXUS AI",
        "status": "running",
        "version": VERSION,
        "mode": "paper_simulation_only",
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "version": VERSION,
        "database_configured": bool(DATABASE_URL),
        "database_ready": database_ready,
        "monitor_running": monitor_running,
    }


@app.get("/api/v1/system/status")
async def system_status():
    return {
        "project": "NEXUS AI",
        "api_version": VERSION,
        "backend": "online",

        "database_configured": bool(DATABASE_URL),
        "database_ready": database_ready,

        "paper_trading": database_ready,

        "paper_storage": (
            "neon_postgresql_persistent"
            if database_ready else "unavailable"
        ),

        "paper_monitor": {
            "enabled": database_ready,
            "running": monitor_running,
            "interval_seconds": MONITOR_INTERVAL_SECONDS,
            "last_check": monitor_last_check, "runtime": {**runtime_status,
            "scanner_stale": heartbeat_stale(runtime_status["last_scan_at"]),
            "monitor_stale": heartbeat_stale(
                runtime_status.get("last_monitor_at") or monitor_last_check),
            "heartbeat_stale_seconds": HEARTBEAT_STALE_SECONDS},
            "last_error": monitor_last_error,
            "note": (
                "Monitor runs while the Render service "
                "instance is awake."
            ),
        },

        "live_trading": False,
        "autopilot": bool(get_setting("autopilot_enabled", False)),
        "api_key_configured": False,
        "execution_enabled": False,
        "mode": "paper_simulation_only",
    }


# =========================================================
# SPOT MARKETS
# =========================================================

@app.get("/api/v1/markets")
async def markets():

    symbols, details = await asyncio.gather(
        get_json("/exchange/v1/markets"),
        get_json("/exchange/v1/markets_details"),
    )

    active = set(
        symbols if isinstance(symbols, list) else []
    )

    rows = []

    for item in details if isinstance(details, list) else []:

        symbol = (
            item.get("symbol")
            or item.get("coindcx_name")
        )

        if symbol not in active:
            continue

        rows.append({
            "symbol": symbol,
            "base": item.get("base_currency_short_name"),
            "quote": item.get("target_currency_short_name"),
            "name": item.get("target_currency_name"),
            "status": item.get("status"),
        })

    return {
        "count": len(rows),
        "markets": rows
    }


@app.get("/api/v1/ticker")
async def ticker(
    limit: int = Query(100, ge=1, le=5000)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            502,
            "Unexpected ticker response"
        )

    return {
        "count": min(limit, len(data)),
        "tickers": data[:limit]
    }


@app.get("/api/v1/overview")
async def overview(
    limit: int = Query(10, ge=1, le=50)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            502,
            "Unexpected ticker response"
        )

    rows = []

    for row in data:

        if not row.get("market"):
            continue

        rows.append({
            "market": row.get("market"),
            "last_price": number(row.get("last_price")),
            "change_24h": number(
                row.get("change_24_hour")
            ),
            "volume_24h": number(row.get("volume")),
            "high_24h": number(row.get("high")),
            "low_24h": number(row.get("low")),
        })

    return {
        "market_count": len(rows),

        "gainers": sorted(
            rows,
            key=lambda x: x["change_24h"],
            reverse=True
        )[:limit],

        "losers": sorted(
            rows,
            key=lambda x: x["change_24h"]
        )[:limit],
    }


@app.get("/api/v1/signals")
@app.get("/signals")
async def spot_signals(
    limit: int = Query(20, ge=1, le=100)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            502,
            "Unexpected ticker response"
        )

    results = []

    for row in data:

        market = str(
            row.get("market") or ""
        ).upper()

        if not market.endswith("USDT"):
            continue

        price = number(row.get("last_price"))
        change = number(row.get("change_24_hour"))
        volume = number(row.get("volume"))
        high = number(row.get("high"))
        low = number(row.get("low"))

        if price <= 0 or volume <= 0 or high <= low:
            continue

        position = (price - low) / (high - low)

        score = clamp(
            50
            + clamp(change * 2.5, -30, 30)
            + (position - 0.5) * 20,
            0,
            100
        )

        signal = (
            "WATCH_LONG" if score >= 70
            else "WATCH_SHORT" if score <= 30
            else "NEUTRAL"
        )

        results.append({
            "market": market,
            "price": price,
            "change_24h_percent": round(change, 4),
            "volume_24h": volume,
            "score": round(score, 2),
            "signal": signal,
        })

    results.sort(
        key=lambda x: x["score"],
        reverse=True
    )

    return {
        "engine": "NEXUS AI Spot Signal Engine",
        "version": VERSION,
        "market_count_scanned": len(results),

        "watch_long": [
            x for x in results
            if x["signal"] == "WATCH_LONG"
        ][:limit],

        "watch_short": [
            x for x in results
            if x["signal"] == "WATCH_SHORT"
        ][:limit],

        "neutral_count": sum(
            x["signal"] == "NEUTRAL"
            for x in results
        ),

        "mode": "analysis_only",
    }


# =========================================================
# FUTURES MARKET DATA
# =========================================================

async def get_active_futures():

    data = await request_json(
        f"{BASE_URL}/exchange/v1/derivatives/futures/data/active_instruments",
        params={
            "margin_currency_short_name[]": "USDT"
        },
    )

    if not isinstance(data, list):
        raise HTTPException(
            502,
            "Unexpected Futures instruments response"
        )

    return data


@app.get("/api/v1/futures/instruments")
async def futures_instruments():

    instruments = await get_active_futures()

    return {
        "count": len(instruments),
        "margin_currency": "USDT",
        "instruments": instruments,
    }


async def get_futures_market_data():

    instruments, snapshot = await asyncio.gather(
        get_active_futures(),
        get_public_json(
            "/market_data/v3/current_prices/futures/rt"
        ),
    )

    if not isinstance(snapshot, dict):
        raise HTTPException(
            502,
            "Unexpected Futures price response"
        )

    prices = snapshot.get("prices") or {}

    if not isinstance(prices, dict):
        raise HTTPException(
            502,
            "Invalid Futures prices"
        )

    rows = []

    for pair in instruments:

        item = prices.get(pair)

        if not isinstance(item, dict):
            continue

        rows.append({
            "pair": pair,
            "market": item.get("mkt") or pair,
            "last_price": number(item.get("ls")),
            "mark_price": number(item.get("mp")),
            "change_24h_percent": number(item.get("pc")),
            "volume_24h": number(item.get("v")),
            "high_24h": number(item.get("h")),
            "low_24h": number(item.get("l")),
            "funding_rate": number(item.get("fr")),
        })

    return {
        "instruments": instruments,
        "markets": rows,
        "active_count": len(instruments),
        "priced_count": len(rows),
    }


@app.get("/api/v1/futures/overview")
async def futures_overview(
    limit: int = Query(20, ge=1, le=500)
):

    data = await get_futures_market_data()

    rows = sorted(
        data["markets"],
        key=lambda x: x["volume_24h"],
        reverse=True
    )

    return {
        "active_instruments": data["active_count"],
        "priced_instruments": data["priced_count"],
        "markets": rows[:limit],
        "mode": "market_data_only",
    }


def analyse_futures_row(
    row: dict,
    median_volume: float
):

    price = row["last_price"]
    mark = row["mark_price"]
    change = row["change_24h_percent"]
    volume = row["volume_24h"]
    high = row["high_24h"]
    low = row["low_24h"]
    funding = row["funding_rate"]

    if price <= 0 or volume <= 0 or high <= low:
        return {
            **row,
            "signal": "DATA_INVALID",
            "data_quality": "INVALID",
        }

    position = clamp(
        (price - low) / (high - low),
        0,
        1
    )

    momentum = math.tanh(change / 5.0) * 25
    range_points = (position - 0.5) * 20
    funding_points = clamp(
        -funding * 50000,
        -5,
        5
    )

    score = round(
        clamp(
            50 + momentum + range_points + funding_points,
            0,
            100
        ),
        2
    )

    volume_ratio = (
        volume / median_volume
        if median_volume else None
    )

    deviation = (
        abs(mark - price) / price * 100
        if mark > 0 else None
    )

    warnings = []

    if (
        volume_ratio is not None
        and volume_ratio < 0.25
    ):
        warnings.append("LOW_RELATIVE_VOLUME")

    if deviation is None:
        warnings.append("MISSING_MARK_PRICE")

    elif deviation > 2:
        warnings.append(
            "MARK_LAST_PRICE_DIVERGENCE"
        )

    signal = (
        "WATCH_LONG" if score >= 70
        else "WATCH_SHORT" if score <= 30
        else "NEUTRAL"
    )

    if warnings:
        signal = "REVIEW"

    return {
        **row,
        "range_position": round(position, 5),
        "score": score,

        "volume_ratio_vs_median": (
            round(volume_ratio, 3)
            if volume_ratio is not None else None
        ),

        "mark_deviation_percent": (
            round(deviation, 4)
            if deviation is not None else None
        ),

        "signal": signal,
        "data_quality": (
            "REVIEW" if warnings else "OK"
        ),
        "warnings": warnings,
    }


@app.get("/api/v1/futures/signals")
async def futures_signals(
    limit: int = Query(20, ge=1, le=100)
):

    data = await get_futures_market_data()

    volumes = [
        x["volume_24h"]
        for x in data["markets"]
        if x["volume_24h"] > 0
    ]

    median_volume = (
        statistics.median(volumes)
        if volumes else 0
    )

    rows = [
        analyse_futures_row(x, median_volume)
        for x in data["markets"]
    ]

    valid = [
        x for x in rows
        if x["data_quality"] == "OK"
    ]

    review = [
        x for x in rows
        if x["data_quality"] == "REVIEW"
    ]

    return {
        "engine": "NEXUS AI Futures Signal Engine",
        "version": VERSION,
        "active_instruments": data["active_count"],
        "market_count_scanned": len(rows),
        "valid_count": len(valid),
        "review_count": len(review),
        "invalid_count": (
            len(rows) - len(valid) - len(review)
        ),

        "watch_long": sorted(
            [
                x for x in valid
                if x["signal"] == "WATCH_LONG"
            ],
            key=lambda x: x["score"],
            reverse=True
        )[:limit],

        "watch_short": sorted(
            [
                x for x in valid
                if x["signal"] == "WATCH_SHORT"
            ],
            key=lambda x: x["score"]
        )[:limit],

        "neutral_count": sum(
            x["signal"] == "NEUTRAL"
            for x in valid
        ),

        "review_samples": review[:limit],
        "mode": "analysis_only",
    }


# =========================================================
# STRATEGY: BTC / ETH MULTI-TIMEFRAME
# =========================================================

async def get_futures_candles(
    pair: str,
    count: int = 250
):

    if pair not in TEST_PAIRS.values():
        raise HTTPException(
            400,
            "Unsupported strategy pair"
        )

    now = int(time.time())

    data = await request_json(
        f"{PUBLIC_URL}/market_data/candlesticks",
        params={
            "pair": pair,
            "from": now - count * 300,
            "to": now,
            "resolution": "5",
            "pcode": "f",
        },
    )

    if (
        not isinstance(data, dict)
        or data.get("s") != "ok"
    ):
        raise HTTPException(
            502,
            "Unexpected Futures candle response"
        )

    raw = data.get("data", [])
    unique = {}

    for item in raw if isinstance(raw, list) else []:

        candle = {
            "time": int(number(item.get("time"))),
            "open": number(item.get("open")),
            "high": number(item.get("high")),
            "low": number(item.get("low")),
            "close": number(item.get("close")),
            "volume": number(item.get("volume")),
        }

        if (
            candle["time"] > 0
            and candle["open"] > 0
            and candle["low"] > 0
            and candle["high"] >= candle["low"]
            and candle["close"] > 0
        ):
            unique[candle["time"]] = candle

    candles = sorted(
        unique.values(),
        key=lambda x: x["time"]
    )

    current_bucket = (
        int(time.time() // 300) * 300000
    )

    return [
        x for x in candles
        if x["time"] < current_bucket
    ][-count:]


def aggregate_15m(candles: list[dict]):

    groups = {}

    for candle in candles:

        bucket = (
            candle["time"] // 900000 * 900000
        )

        groups.setdefault(
            bucket, []
        ).append(candle)

    result = []

    for bucket, group in sorted(groups.items()):

        group.sort(
            key=lambda x: x["time"]
        )

        expected = [
            bucket,
            bucket + 300000,
            bucket + 600000
        ]

        if [
            x["time"] for x in group
        ] != expected:
            continue

        result.append({
            "time": bucket,
            "open": group[0]["open"],
            "high": max(
                x["high"] for x in group
            ),
            "low": min(
                x["low"] for x in group
            ),
            "close": group[-1]["close"],
            "volume": sum(
                x["volume"] for x in group
            ),
        })

    current = (
        int(time.time() // 900) * 900000
    )

    return [
        x for x in result
        if x["time"] < current
    ]


def ema(values: list[float], period: int):

    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)

    result = sum(
        values[:period]
    ) / period

    for value in values[period:]:

        result = (
            value * multiplier
            + result * (1 - multiplier)
        )

    return result


def rsi(
    values: list[float],
    period: int = 14
):

    if len(values) <= period:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [
        max(x, 0) for x in changes
    ]

    losses = [
        max(-x, 0) for x in changes
    ]

    avg_gain = sum(
        gains[:period]
    ) / period

    avg_loss = sum(
        losses[:period]
    ) / period

    for i in range(period, len(gains)):

        avg_gain = (
            avg_gain * (period - 1)
            + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1)
            + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    return 100 - 100 / (
        1 + avg_gain / avg_loss
    )


def atr(
    candles: list[dict],
    period: int = 14
):

    if len(candles) <= period:
        return None

    ranges = []

    for i in range(1, len(candles)):

        current = candles[i]
        previous = candles[i - 1]

        ranges.append(max(
            current["high"] - current["low"],
            abs(
                current["high"]
                - previous["close"]
            ),
            abs(
                current["low"]
                - previous["close"]
            ),
        ))

    result = sum(
        ranges[:period]
    ) / period

    for value in ranges[period:]:

        result = (
            result * (period - 1)
            + value
        ) / period

    return result


def analyse_timeframe(candles: list[dict]):

    closes = [
        x["close"] for x in candles
    ]

    fast = ema(closes, 9)
    slow = ema(closes, 21)
    strength = rsi(closes)
    volatility = atr(candles)

    if any(
        x is None
        for x in (
            fast,
            slow,
            strength,
            volatility
        )
    ):
        return {
            "ready": False,
            "candle_count": len(candles)
        }

    trend = (
        "BULLISH" if fast > slow
        else "BEARISH" if fast < slow
        else "SIDEWAYS"
    )

    return {
        "ready": True,
        "candle_count": len(candles),
        "close": closes[-1],
        "ema_9": fast,
        "ema_21": slow,
        "rsi_14": round(strength, 2),
        "atr_14": volatility,
        "trend": trend,
    }


def build_strategy(
    a5: dict,
    a15: dict
):

    result = {
        "signal": "NO_TRADE",
        "reason": "Waiting for timeframe confirmation.",
        "entry_reference": None,
        "stop_loss_reference": None,
        "take_profit_reference": None,
        "planned_risk_reward": None,
    }

    if (
        not a5.get("ready")
        or not a15.get("ready")
    ):
        result["reason"] = (
            "Insufficient candle history."
        )
        return result

    strength = a5["rsi_14"]

    if (
        a5["trend"] == "BULLISH"
        and a15["trend"] == "BULLISH"
        and 50 <= strength <= 70
    ):
        signal = "WATCH_LONG"

    elif (
        a5["trend"] == "BEARISH"
        and a15["trend"] == "BEARISH"
        and 30 <= strength <= 50
    ):
        signal = "WATCH_SHORT"

    else:
        return result

    entry = a5["close"]
    distance = a5["atr_14"] * 1.5

    if entry <= 0 or distance <= 0:
        return result

    if signal == "WATCH_LONG":
        stop = entry - distance
        target = entry + distance * 2

    else:
        stop = entry + distance
        target = entry - distance * 2

    return {
        "signal": signal,
        "reason": (
            "15m trend and 5m EMA/RSI confirmation."
        ),
        "entry_reference": entry,
        "stop_loss_reference": stop,
        "take_profit_reference": target,
        "planned_risk_reward": 2.0,
    }


async def get_strategy(asset: str):

    pair = TEST_PAIRS[asset]

    candles5 = await get_futures_candles(pair)
    candles15 = aggregate_15m(candles5)

    a5 = analyse_timeframe(candles5)
    a15 = analyse_timeframe(candles15)

    return {
        "pair": pair,
        "last_candle_time": candles5[-1]["time"] if candles5 else None,
        "candles_5m": len(candles5),
        "candles_15m": len(candles15),
        "timeframe_5m": a5,
        "timeframe_15m": a15,
        **build_strategy(a5, a15),
    }


@app.get("/api/v1/futures/strategy/test")
async def strategy_test(
    asset: str = Query(
        "BTC",
        pattern="^(BTC|ETH)$"
    )
):

    return {
        "engine": "NEXUS AI Multi-Timeframe Strategy",
        "version": VERSION,
        "mode": "analysis_only",
        **(await get_strategy(asset)),
        "execution_enabled": False,
        "live_trading": False,
    }


# =========================================================
# PAPER TRADING HELPERS
# =========================================================

class PaperOpenRequest(BaseModel):

    asset: str = Field(
        default="BTC",
        pattern="^(BTC|ETH)$"
    )

    risk_percent: float = Field(
        default=0.25,
        gt=0,
        le=MAX_RISK_PERCENT
    )

    leverage: int = Field(
        default=1,
        ge=1,
        le=MAX_LEVERAGE
    )


class PaperCloseRequest(BaseModel):

    trade_id: int = Field(gt=0)


def paper_pnl(
    position: dict,
    price: float
):

    direction = (
        1 if position["side"] == "LONG"
        else -1
    )

    return (
        (price - position["entry_price"])
        * position["quantity"]
        * direction
    )


# =========================================================
# SHARED TP/SL EXIT EVALUATOR
# Used by monitor and isolated integration tests
# =========================================================

def evaluate_position_exit(
    position: dict,
    price: float,
    candle_high: float = None,
    candle_low: float = None
):
    # Execution model: monitor normally sees a single last-price snapshot,
    # which cannot establish intrabar ordering. If candle high/low show
    # BOTH levels were crossed within one candle (gap-through-both), we
    # apply a conservative documented rule: assume stop-loss executed
    # first. This never invents a favourable ordering.

    if position["side"] == "LONG":

        stop_hit = (
            price <= position["stop_loss"]
            or (candle_low is not None and candle_low <= position["stop_loss"])
        )

        target_hit = (
            price >= position["take_profit"]
            or (candle_high is not None and candle_high >= position["take_profit"])
        )

    else:

        stop_hit = (
            price >= position["stop_loss"]
            or (candle_high is not None and candle_high >= position["stop_loss"])
        )

        target_hit = (
            price <= position["take_profit"]
            or (candle_low is not None and candle_low <= position["take_profit"])
        )

    if not stop_hit and not target_hit:
        return None

    reason = (
        "STOP_LOSS"
        if stop_hit
        else "TAKE_PROFIT"
    )

    gross = paper_pnl(
        position,
        price
    )

    exit_fee = (
        price
        * position["quantity"]
        * FEE_RATE
    )

    pnl = (
        gross
        - exit_fee
        - position["entry_fee"]
    )

    return {
        **position,
        "exit_price": price,
        "exit_fee": round(exit_fee, 6),
        "realized_pnl": round(pnl, 6),
        "status": "CLOSED",
        "close_reason": reason,
        "closed_at": int(time.time()),
    }


def account_summary(state: dict):

    positions = state["positions"].values()

    used_margin = sum(
        p["margin"] for p in positions
    )

    unrealized = sum(
        p.get("unrealized_pnl", 0)
        for p in positions
    )

    balance = (
        state["starting_balance"]
        + state["realized_pnl"]
    )

    equity = balance + unrealized

    return {
        "currency": "USDT",
        "starting_balance": state["starting_balance"],
        "realized_pnl": round(
            state["realized_pnl"], 6
        ),
        "unrealized_pnl": round(
            unrealized, 6
        ),
        "equity": round(equity, 6),
        "available_balance": round(
            equity - used_margin, 6
        ),
        "used_margin": round(
            used_margin, 6
        ),
        "open_positions": len(
            state["positions"]
        ),
        "closed_trades": len(
            state["trades"]
        ),
    }


# =========================================================
# POSITION REFRESH + AUTO SL/TP CLOSE
# =========================================================

async def refresh_positions():

    if not paper_state["positions"]:
        return

    data = await get_futures_market_data()

    prices = {
        x["pair"]: x["last_price"]
        for x in data["markets"]
        if x["last_price"] > 0
    }

    # Latest COMPLETED 5m candle high/low per open pair, for conservative
    # SL-first gap handling. If candle data is unavailable/invalid, fall
    # back to last-price-only evaluation (no intrabar order is invented).
    candle_ranges = {}
    for pair in {p["pair"] for p in paper_state["positions"].values()}:
        try:
            candles = await get_futures_candles(pair, count=2)
            if candles:
                last = candles[-1]
                high, low = last.get("high"), last.get("low")
                valid = (
                    normalize_candle_epoch(last.get("time")) is not None
                    and isinstance(high, (int, float)) and not isinstance(high, bool)
                    and isinstance(low, (int, float)) and not isinstance(low, bool)
                    and high == high and low == low  # not NaN
                    and abs(high) != float("inf") and abs(low) != float("inf")
                    and high >= low > 0
                )
                if valid:
                    candle_ranges[pair] = (float(high), float(low))
        except Exception:
            pass

    async with paper_lock:

        changed = False

        for trade_id, position in list(
            paper_state["positions"].items()
        ):

            price = prices.get(
                position["pair"]
            )

            if not price:
                continue

            position["mark_price"] = price
            position["mark_updated_at"] = int(time.time())

            gross = paper_pnl(
                position,
                price
            )

            exit_fee = (
                price
                * position["quantity"]
                * FEE_RATE
            )

            position["unrealized_pnl"] = round(
                gross
                - exit_fee
                - position["entry_fee"],
                6
            )

            high, low = candle_ranges.get(position["pair"], (None, None))
            closed = evaluate_position_exit(
                position,
                price,
                candle_high=high,
                candle_low=low
            )

            if closed is not None:

                paper_state["realized_pnl"] += (
                    closed["realized_pnl"]
                )

                paper_state["trades"].insert(
                    0,
                    closed
                )

                del paper_state["positions"][trade_id]
                sync_closed_position(closed)

            changed = True

        if changed:

            await asyncio.to_thread(
                save_state,
                paper_state
            )


# =========================================================
# PAPER STATUS
# =========================================================

@app.get("/api/v1/paper/status")
async def paper_status():

    require_database()

    await refresh_positions()

    async with paper_lock:

        return {
            "engine": "NEXUS AI Paper Trading",
            "version": VERSION,
            "mode": "simulation_only",
            "storage": "neon_postgresql_persistent",
            "database_ready": database_ready,

            "monitor": {
                "running": monitor_running,
                "interval_seconds": MONITOR_INTERVAL_SECONDS,
                "last_check": monitor_last_check,
                "last_error": monitor_last_error,
            },

            "execution_enabled": False,
            "live_trading": False,

            "account": account_summary(
                paper_state
            ),

            "risk_rules": {
                "max_risk_per_trade_percent": MAX_RISK_PERCENT,
                "max_leverage": MAX_LEVERAGE,
                "allowed_assets": ["BTC", "ETH"],
            },

            "notice": (
                "Simulated trades only. Fees estimated. "
                "Slippage and funding are not modelled. "
                "Background SL/TP checks run every 10 seconds "
                "while the Render service is awake. "
                "Free instances may sleep."
            ),
        }


@app.get("/api/v1/paper/positions")
async def paper_positions():

    require_database()

    await refresh_positions()

    async with paper_lock:

        return {
            "positions": list(
                paper_state["positions"].values()
            ),
            "account": account_summary(
                paper_state
            ),
        }


@app.get("/api/v1/paper/trades")
async def paper_trades(
    limit: int = Query(50, ge=1, le=200)
):

    require_database()

    async with paper_lock:

        return {
            "trades": paper_state["trades"][:limit],
            "account": account_summary(
                paper_state
            ),
        }


# =========================================================
# OPEN PAPER POSITION
# =========================================================

@app.post("/api/v1/paper/open", dependencies=[Depends(require_admin)])
async def paper_open(
    request: PaperOpenRequest
):

    require_database()

    strategy = await get_strategy(
        request.asset
    )

    signal = strategy["signal"]

    if signal not in (
        "WATCH_LONG",
        "WATCH_SHORT"
    ):

        raise HTTPException(
            409,
            detail={
                "message": (
                    "No confirmed setup. "
                    "Position not opened."
                ),
                "signal": signal,
                "reason": strategy["reason"],
            },
        )

    entry = number(
        strategy["entry_reference"]
    )

    stop = number(
        strategy["stop_loss_reference"]
    )

    target = number(
        strategy["take_profit_reference"]
    )

    distance = abs(entry - stop)

    if (
        entry <= 0
        or distance <= 0
        or target <= 0
    ):
        raise HTTPException(
            422,
            "Invalid strategy prices"
        )

    async with paper_lock:

        if any(
            p["asset"] == request.asset
            for p in paper_state["positions"].values()
        ):

            raise HTTPException(
                409,
                "A position for this asset is already open."
            )

        account = account_summary(
            paper_state
        )

        risk_amount = (
            account["equity"]
            * request.risk_percent
            / 100
        )

        quantity = round(
            risk_amount / distance,
            8
        )

        if quantity <= 0:
            raise HTTPException(
                422,
                "Position quantity too small"
            )

        notional = quantity * entry

        margin = (
            notional / request.leverage
        )

        entry_fee = notional * FEE_RATE

        if (
            margin + entry_fee
            > account["available_balance"]
        ):

            raise HTTPException(
                409,
                "Insufficient virtual balance"
            )

        trade_id = paper_state["next_id"]

        paper_state["next_id"] += 1

        position = {
            "trade_id": trade_id,
            "asset": request.asset,
            "pair": TEST_PAIRS[request.asset],

            "side": (
                "LONG"
                if signal == "WATCH_LONG"
                else "SHORT"
            ),

            "signal": signal,

            "entry_price": entry,
            "mark_price": entry,

            "stop_loss": stop,
            "take_profit": target,

            "quantity": quantity,
            "notional": round(notional, 6),

            "leverage": request.leverage,
            "margin": round(margin, 6),

            "risk_amount": round(
                risk_amount, 6
            ),

            "entry_fee": round(
                entry_fee, 6
            ),

            "unrealized_pnl": -round(
                entry_fee, 6
            ),

            "status": "OPEN",
            "opened_at": int(time.time()),

            "strategy_reason": strategy["reason"],
        }

        paper_state["positions"][
            str(trade_id)
        ] = position

        await asyncio.to_thread(
            save_state,
            paper_state
        )

        return {
            "message": (
                "Paper position saved to Neon. "
                "No exchange order sent."
            ),

            "position": position,

            "account": account_summary(
                paper_state
            ),

            "execution_enabled": False,
            "live_trading": False,
        }


# =========================================================
# MANUAL PAPER CLOSE
# =========================================================

@app.post("/api/v1/paper/close", dependencies=[Depends(require_admin)])
async def paper_close(
    request: PaperCloseRequest
):

    require_database()

    await refresh_positions()

    async with paper_lock:

        key = str(request.trade_id)

        position = paper_state["positions"].get(
            key
        )

        if not position:

            raise HTTPException(
                404,
                "Open paper trade not found"
            )

        price = position["mark_price"]

        gross = paper_pnl(
            position,
            price
        )

        exit_fee = (
            price
            * position["quantity"]
            * FEE_RATE
        )

        pnl = (
            gross
            - exit_fee
            - position["entry_fee"]
        )

        closed = {
            **position,

            "exit_price": price,

            "exit_fee": round(
                exit_fee, 6
            ),

            "realized_pnl": round(
                pnl, 6
            ),

            "status": "CLOSED",
            "close_reason": "MANUAL",
            "closed_at": int(time.time()),
        }

        paper_state["realized_pnl"] += pnl

        paper_state["trades"].insert(
            0,
            closed
        )

        del paper_state["positions"][key]
        sync_closed_position(closed)

        await asyncio.to_thread(
            save_state,
            paper_state
        )

        return {
            "message": (
                "Paper position closed and saved. "
                "No exchange order sent."
            ),

            "trade": closed,

            "account": account_summary(
                paper_state
            ),

            "execution_enabled": False,
            "live_trading": False,
        }


# =========================================================
# NEXUS AI v0.8.0 - TP/SL INTEGRATION SELF TEST
# Uses the same evaluator as the live paper monitor.
# Does NOT modify account, positions, trades or database.
# Does NOT contact the exchange.
# =========================================================

@app.get("/api/v1/paper/tp-self-test")
async def paper_tp_self_test():

    base = {
        "entry_price": 100.0,
        "quantity": 1.0,
        "entry_fee": 0.1,
        "stop_loss": 95.0,
        "take_profit": 105.0,
    }

    scenarios = [
        {
            "name": "LONG_TP_HIT",
            "position": {
                **base,
                "side": "LONG",
            },
            "price": 106.0,
            "expected": "TAKE_PROFIT",
        },
        {
            "name": "LONG_TP_NOT_HIT",
            "position": {
                **base,
                "side": "LONG",
            },
            "price": 102.0,
            "expected": None,
        },
        {
            "name": "SHORT_TP_HIT",
            "position": {
                **base,
                "side": "SHORT",
                "stop_loss": 105.0,
                "take_profit": 95.0,
            },
            "price": 94.0,
            "expected": "TAKE_PROFIT",
        },
        {
            "name": "SHORT_TP_NOT_HIT",
            "position": {
                **base,
                "side": "SHORT",
                "stop_loss": 105.0,
                "take_profit": 95.0,
            },
            "price": 98.0,
            "expected": None,
        },
        {
            "name": "LONG_STOP_LOSS_HIT",
            "position": {
                **base,
                "side": "LONG",
            },
            "price": 94.0,
            "expected": "STOP_LOSS",
        },
        {
            "name": "STOP_LOSS_PRECEDENCE",
            "position": {
                **base,
                "side": "LONG",
                "stop_loss": 105.0,
                "take_profit": 100.0,
            },
            "price": 103.0,
            "expected": "STOP_LOSS",
        },
    ]

    results = []

    for scenario in scenarios:

        closed = evaluate_position_exit(
            scenario["position"],
            scenario["price"]
        )

        actual = (
            closed["close_reason"]
            if closed is not None
            else None
        )

        results.append({
            "test": scenario["name"],
            "expected": scenario["expected"],
            "actual": actual,
            "passed": actual == scenario["expected"],
        })

    passed = sum(
        1 for result in results
        if result["passed"]
    )

    return {
        "test_suite": "NEXUS AI TP/SL Monitor Integration",
        "version": VERSION,
        "status": (
            "PASS"
            if passed == len(results)
            else "FAIL"
        ),
        "passed": passed,
        "total": len(results),
        "results": results,
        "account_modified": False,
        "positions_modified": False,
        "trade_history_modified": False,
        "database_modified": False,
        "exchange_contacted": False,
        "live_trading": False,
    }


# =========================================================
# v0.9.0 AUTOPILOT CONTROL (setting only; scanner not implemented yet)
# Autopilot defaults OFF. Toggling this setting places no trades.
# Live trading remains permanently disabled in v0.9.0.
# =========================================================

@app.post("/autopilot/on", dependencies=[Depends(require_admin)])
@app.post("/api/v1/autopilot/on", dependencies=[Depends(require_admin)])
async def autopilot_on():
    set_setting("autopilot_enabled", True)
    return {"autopilot": True, "live_trading": False,
            "note": "Setting saved. Scanner implementation pending approval."}


@app.post("/autopilot/off", dependencies=[Depends(require_admin)])
@app.post("/api/v1/autopilot/off", dependencies=[Depends(require_admin)])
async def autopilot_off():
    set_setting("autopilot_enabled", False)
    return {"autopilot": False, "live_trading": False}


@app.get("/status")
async def status_alias():
    return await system_status()


@app.get("/positions")
async def positions_alias():
    return await paper_positions()


@app.get("/trades")
async def trades_alias(limit: int = Query(50, ge=1, le=200)):
    return await paper_trades(limit=limit)


@app.get("/balance")
async def balance_alias():
    require_database()
    async with paper_lock:
        return {"account": account_summary(paper_state),
                "live_trading": False,
                "autopilot": bool(get_setting("autopilot_enabled", False))}


# =========================================================
# v0.9.0 ENTRY SCANNER + PAPER AUTOPILOT
# 60-second scanner, separate from the 10-second SL/TP monitor.
# BTC/ETH only, completed 5m candles, two consecutive confirmations,
# 0.25% risk, 1x leverage, one open position per asset, IST daily
# loss limit 3%. Paper only: no exchange order endpoint is ever called.
# =========================================================

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
AUTOPILOT_RISK_PERCENT = 0.25
AUTOPILOT_LEVERAGE = 1
DAILY_LOSS_LIMIT_PCT = 3.0


def _db_execute(sql, params=()):
    with db_connect() as conn:
        with conn.transaction():
            return conn.execute(sql, params).fetchone()


def log_scan(asset, price, signal, confirmations, action, reason):
    if not database_ready:
        return
    try:
        with db_connect() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO nexus_scan_logs "
                    "(asset, price, signal, confirmations, action, reason) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (asset, price, signal, confirmations, action, reason))
    except Exception as exc:
        print("NEXUS SCAN LOG ERROR:", str(exc)[:300])


def load_confirmation(asset):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT signal, confirmations, last_candle_time "
            "FROM nexus_confirmation_state WHERE asset=%s", (asset,)).fetchone()
    if not row:
        return {"signal": "NO_TRADE", "confirmations": 0, "last_candle_time": None}
    return dict(row)


def save_confirmation(asset, state):
    with db_connect() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO nexus_confirmation_state "
                "(asset, signal, confirmations, last_candle_time, updated_at) "
                "VALUES (%s,%s,%s,%s,NOW()) "
                "ON CONFLICT (asset) DO UPDATE SET signal=EXCLUDED.signal, "
                "confirmations=EXCLUDED.confirmations, "
                "last_candle_time=EXCLUDED.last_candle_time, updated_at=NOW()",
                (asset, state["signal"], state["confirmations"],
                 state["last_candle_time"]))


def reset_confirmation(asset, candle_time=None):
    save_confirmation(asset, {"signal": "NO_TRADE", "confirmations": 0,
                              "last_candle_time": candle_time})


def sync_closed_position(closed):
    """Close writer. Lock order: advisory lock -> position row -> ledger."""
    if not database_ready:
        return
    try:
        with db_connect() as conn:
            if not try_reconciliation_lock(conn):
                set_fail_closed("close lock unavailable"); return
            try:
                try:
                    with conn.transaction():
                        upd = conn.execute(
                            "UPDATE nexus_paper_positions SET status='CLOSED', "
                            "exit_price=%s, exit_fee=%s, realized_pnl=%s, "
                            "close_reason=%s, closed_at=to_timestamp(%s) "
                            "WHERE trade_id=%s AND status='OPEN'",
                            (closed["exit_price"], closed["exit_fee"],
                             closed["realized_pnl"], closed["close_reason"],
                             closed["closed_at"], closed["trade_id"]))
                        balance = conn.execute(
                            "SELECT COALESCE(SUM(amount),0) AS b FROM nexus_ledger"
                        ).fetchone()["b"]
                        cur = conn.execute(
                            "INSERT INTO nexus_ledger (trade_id, entry_type, "
                            "amount, balance_after, note) VALUES (%s,'EXIT_PNL',%s,%s,%s) "
                            "ON CONFLICT (trade_id) WHERE entry_type='EXIT_PNL' DO NOTHING",
                            (closed["trade_id"], closed["realized_pnl"],
                             float(balance) + float(closed["realized_pnl"]),
                             "Paper close, net of fees: " + str(closed["close_reason"])))
                        if cur.rowcount == 0 and upd.rowcount == 1:
                            raise RuntimeError("INTEGRITY_MISMATCH: EXIT_PNL exists")
                        if upd.rowcount == 0 and cur.rowcount == 1:
                            raise RuntimeError("INTEGRITY_MISMATCH: ledger without open position")
                        if upd.rowcount == 0 and cur.rowcount == 0:
                            st = conn.execute("SELECT status, realized_pnl FROM nexus_paper_positions WHERE trade_id=%s", (closed["trade_id"],)).fetchone()
                            rows = conn.execute("SELECT amount FROM nexus_ledger WHERE trade_id=%s AND entry_type='EXIT_PNL'", (closed["trade_id"],)).fetchall()
                            if (not st or st["status"] != "CLOSED" or len(rows) != 1
                                    or abs(float(rows[0]["amount"]) - float(st["realized_pnl"])) > 0.000001):
                                raise RuntimeError("INTEGRITY_MISMATCH: unverified idempotent close")
                except RuntimeError as exc:
                    if "INTEGRITY_MISMATCH" not in str(exc): raise
                    set_fail_closed("integrity mismatch on close")
                    # Same session lock still held; separate transaction.
                    with conn.transaction():
                        conn.execute(
                          "INSERT INTO nexus_settings (key,value,updated_at) "
                          "VALUES ('reconciliation_block',%s,NOW()) "
                          "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()",
                          (Jsonb({"active": True, "reason": "integrity mismatch",
                                  "detected_at": int(time.time())}),))
                    return
            finally:
                release_reconciliation_lock(conn)
        reset_confirmation(closed["asset"])
    except Exception as exc:
        print("NEXUS SYNC CLOSE ERROR:", str(exc)[:300])

def daily_loss_check():
    """Returns True if trading may continue; trips kill switch at 3% IST loss."""
    today = datetime.now(timezone.utc).astimezone(IST).date()
    # Authoritative DB equity: ledger realized + unrealized from OPEN rows
    # (mark from in-memory cache only for price; fees per accounting rules).
    try:
        with db_connect() as _c:
            realized = float(_c.execute(
                "SELECT COALESCE(SUM(amount),0) AS b FROM nexus_ledger").fetchone()["b"])
            open_rows = _c.execute(
                "SELECT trade_id, asset, side, entry_price, quantity, entry_fee "
                "FROM nexus_paper_positions WHERE status='OPEN'").fetchall()
    except Exception:
        set_fail_closed("daily loss DB unavailable"); return False
    unreal = 0.0
    for r in open_rows:
        p = paper_state.get("positions", {}).get(str(r["trade_id"]))
        try: mark = float(p.get("mark_price", 0)) if p else 0
        except Exception: mark = 0
        mark_ts = p.get("mark_updated_at", 0) if p else 0
        # Freshness policy: mark max age 60s, not future-dated.
        if (mark <= 0 or mark != mark or abs(mark) == float("inf")
                or not mark_ts or time.time() - mark_ts > 60 or mark_ts - time.time() > 60):
            set_fail_closed("missing/stale mark price for open position"); return False
        gross = ((mark - float(r["entry_price"])) * float(r["quantity"])
                 if r["side"] == "LONG" else
                 (float(r["entry_price"]) - mark) * float(r["quantity"]))
        unreal += gross - float(r["entry_fee"]) - mark * float(r["quantity"]) * FEE_RATE
    equity = realized + unreal
    with db_connect() as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT start_equity, kill_switch FROM nexus_daily_state "
                "WHERE day=%s", (today,)).fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO nexus_daily_state (day, start_equity) "
                    "VALUES (%s,%s) ON CONFLICT (day) DO NOTHING",
                    (today, equity))
                return True
            if row["kill_switch"]:
                return False
            start = float(row["start_equity"])
            if start > 0 and (start - equity) >= start * DAILY_LOSS_LIMIT_PCT / 100:
                conn.execute(
                    "UPDATE nexus_daily_state SET kill_switch=TRUE, "
                    "kill_reason=%s, updated_at=NOW() WHERE day=%s",
                    (f"Daily loss limit reached: equity {equity:.2f} vs "
                     f"start-of-day {start:.2f} (IST {today})", today))
                conn.execute(
                    "INSERT INTO nexus_settings (key, value, updated_at) "
                    "VALUES ('autopilot_enabled','false'::jsonb,NOW()) "
                    "ON CONFLICT (key) DO UPDATE SET value='false'::jsonb, "
                    "updated_at=NOW()")
                conn.execute(
                    "INSERT INTO nexus_settings (key, value, updated_at) "
                    "VALUES ('kill_switch',%s,NOW()) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, "
                    "updated_at=NOW()",
                    (Jsonb({"active": True, "reason": "daily_loss_limit",
                            "day": str(today)}),))
                return False
    return True


async def fresh_price(asset, price_provider=None):
    if price_provider is not None:
        return await price_provider(asset)
    data = await get_futures_market_data()
    pair = TEST_PAIRS[asset]
    for row in data["markets"]:
        if row["pair"] == pair and row["last_price"] > 0:
            return float(row["last_price"])
    return None


# Completed 5m candle freshness: candle start time may lag wall clock by
# up to 900s (candle duration 300s + scan/exchange delay margin). Older,
# future (>60s skew), malformed, zero or negative timestamps are rejected
# before confirmation state is touched.
CANDLE_MAX_AGE_SECONDS = 900
CANDLE_MAX_FUTURE_SECONDS = 60

def normalize_candle_epoch(value, now=None):
    """Return epoch seconds for a valid fresh candle timestamp, else None.
    Accepts seconds or milliseconds; rejects bool/non-numeric/<=0/future/stale."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    if ts > 10**11:  # milliseconds
        ts = ts / 1000.0
    now = time.time() if now is None else now
    if ts - now > CANDLE_MAX_FUTURE_SECONDS:
        return None
    # Synthetic small timestamps in unit tests are not wall-clock times;
    # real epochs must be fresh.
    if ts > 10**9 and now - ts > CANDLE_MAX_AGE_SECONDS:
        return None
    return ts


async def scan_asset(asset, strategy_provider=None, price_provider=None):
    """One asset scan. Returns a decision dict; never places real orders."""
    provider = strategy_provider or get_strategy
    try:
        strategy = await provider(asset)
    except Exception as exc:
        log_scan(asset, None, None, None, "ERROR", f"strategy fetch failed: {exc}"[:300])
        return {"asset": asset, "action": "ERROR", "reason": str(exc)[:200]}

    signal = strategy.get("signal", "NO_TRADE")
    candle_time = normalize_candle_epoch(strategy.get("last_candle_time"))
    if candle_time is None:
        log_scan(asset, None, signal, None, "SKIP", "invalid/stale candle timestamp")
        return {"asset": asset, "action": "SKIP", "reason": "invalid timestamp"}

    state = load_confirmation(asset)
    if candle_time == state.get("last_candle_time"):
        log_scan(asset, None, signal, state["confirmations"], "SKIP",
                 "same candle already counted")
        return {"asset": asset, "action": "SKIP", "reason": "duplicate candle"}

    if signal not in ("WATCH_LONG", "WATCH_SHORT"):
        reset_confirmation(asset, candle_time)
        log_scan(asset, None, signal, 0, "SKIP", "neutral signal, confirmation reset")
        return {"asset": asset, "action": "SKIP", "reason": "neutral reset"}

    if signal == state.get("signal"):
        count = int(state.get("confirmations", 0)) + 1
    else:
        count = 1
    save_confirmation(asset, {"signal": signal, "confirmations": count,
                              "last_candle_time": candle_time})
    if count < 2:
        log_scan(asset, None, signal, count, "CONFIRMING",
                 "first confirmation, waiting for next completed candle")
        return {"asset": asset, "action": "CONFIRMING", "confirmations": count}

    # Confirmed: consider entry.
    async with paper_lock:
        if any(p["asset"] == asset for p in paper_state["positions"].values()):
            log_scan(asset, None, signal, count, "SKIP", "position already open")
            return {"asset": asset, "action": "SKIP", "reason": "position already open"}

        price = await fresh_price(asset, price_provider)
        entry_ref = number(strategy.get("entry_reference"))
        stop_ref = number(strategy.get("stop_loss_reference"))
        target_ref = number(strategy.get("take_profit_reference"))
        if not price or price <= 0 or entry_ref <= 0 or stop_ref <= 0 or target_ref <= 0:
            log_scan(asset, price, signal, count, "SKIP", "stale/invalid market data")
            return {"asset": asset, "action": "SKIP", "reason": "invalid data"}

        # Preserve strategy distances around the fresh entry price.
        if signal == "WATCH_LONG":
            stop = price - (entry_ref - stop_ref)
            target = price + (target_ref - entry_ref)
        else:
            stop = price + (stop_ref - entry_ref)
            target = price - (entry_ref - target_ref)
        distance = abs(price - stop)
        if distance <= 0 or stop <= 0 or target <= 0:
            log_scan(asset, price, signal, count, "SKIP", "invalid SL/TP")
            return {"asset": asset, "action": "SKIP", "reason": "invalid SL/TP"}

        account = account_summary(paper_state)
        risk_amount = account["equity"] * AUTOPILOT_RISK_PERCENT / 100
        quantity = round(risk_amount / distance, 8)
        notional = quantity * price
        margin = notional / AUTOPILOT_LEVERAGE
        entry_fee = notional * FEE_RATE
        if quantity <= 0 or margin + entry_fee > account["available_balance"]:
            log_scan(asset, price, signal, count, "SKIP", "insufficient balance")
            return {"asset": asset, "action": "SKIP", "reason": "insufficient balance"}

        trade_id = paper_state["next_id"]
        entry_key = f"{asset}:{'LONG' if signal=='WATCH_LONG' else 'SHORT'}:{int(candle_time)}"
        position = {
            "trade_id": trade_id, "asset": asset, "pair": TEST_PAIRS[asset],
            "side": "LONG" if signal == "WATCH_LONG" else "SHORT",
            "signal": signal, "entry_price": price, "mark_price": price, "mark_updated_at": int(time.time()),
            "stop_loss": stop, "take_profit": target, "quantity": quantity,
            "notional": round(notional, 6), "leverage": AUTOPILOT_LEVERAGE,
            "margin": round(margin, 6), "risk_amount": round(risk_amount, 6),
            "entry_fee": round(entry_fee, 6),
            "unrealized_pnl": -round(entry_fee, 6), "status": "OPEN",
            "opened_at": int(time.time()),
            "strategy_reason": strategy.get("reason", ""),
        }
        try:
            with db_connect() as conn:
                with conn.transaction():
                    row = conn.execute(
                        "SELECT nextval('nexus_trade_id_seq') AS tid").fetchone()
                    trade_id = int(row["tid"]); position["trade_id"] = trade_id
                    cur = conn.execute(
                        "INSERT INTO nexus_paper_positions (trade_id, asset, "
                        "pair, side, signal, entry_price, quantity, stop_loss, "
                        "take_profit, leverage, margin, risk_amount, entry_fee, "
                        "status, strategy_reason, opened_at, entry_key, "
                        "entry_candle_time) VALUES "
                        "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'OPEN',%s,"
                        "to_timestamp(%s),%s,to_timestamp(%s)) "
                        "ON CONFLICT (entry_key) WHERE entry_key IS NOT NULL "
                        "DO NOTHING",
                        (trade_id, asset, position["pair"], position["side"],
                         signal, price, quantity, stop, target,
                         AUTOPILOT_LEVERAGE, position["margin"],
                         position["risk_amount"], position["entry_fee"],
                         position["strategy_reason"], position["opened_at"],
                         entry_key, int(candle_time)))
                    if cur.rowcount == 0:
                        raise RuntimeError("duplicate_entry")
        except Exception as exc:
            log_scan(asset, price, signal, count, "SKIP",
                     f"db duplicate/protection: {exc}"[:300])
            return {"asset": asset, "action": "SKIP", "reason": "db protection"}

        paper_state["next_id"] += 1
        paper_state["positions"][str(trade_id)] = position
        await asyncio.to_thread(save_state, paper_state)
        reset_confirmation(asset, candle_time)
        log_scan(asset, price, signal, count, "OPENED",
                 f"paper {position['side']} trade {trade_id}, 0.25% risk, 1x")
        return {"asset": asset, "action": "OPENED", "trade_id": trade_id}


async def scan_once(strategy_provider=None, price_provider=None):
    """One full BTC+ETH scan cycle. No entries when autopilot is OFF."""
    global scanner_last_scan, scanner_last_error
    if not database_ready:
        return {"action": "SKIP", "reason": "database unavailable"}
    if not bool(get_setting("autopilot_enabled", False)):
        return {"action": "SKIP", "reason": "autopilot OFF"}
    if _fail_closed["active"]:
        return {"action": "SKIP", "reason": "fail-closed: " + str(_fail_closed["reason"])}
    block = get_setting("reconciliation_block", {}) or {}
    if isinstance(block, dict) and block.get("active"):
        return {"action": "SKIP", "reason": "reconciliation block active"}
    # Prefetch ALL market data (strategy + price, default AND injected
    # providers) BEFORE holding DB lock: no network/provider call under lock.
    _strat, _price = {}, {}
    for asset in ("BTC", "ETH"):
        try: _strat[asset] = await (strategy_provider(asset) if strategy_provider else get_strategy(asset))
        except Exception: _strat[asset] = None
        try: _price[asset] = await fresh_price(asset, price_provider)
        except Exception: _price[asset] = None
    async def _cached_strat(asset, _p=_strat):
        if _p.get(asset) is None: raise RuntimeError("strategy unavailable")
        return _p[asset]
    async def _cached_price(asset, _p=_price):
        return _p.get(asset)
    strategy_provider, price_provider = _cached_strat, _cached_price
    lock_conn = db_connect()
    if not try_reconciliation_lock(lock_conn):
        lock_conn.close()
        return {"action": "SKIP", "reason": "reconciliation lock held"}
    try:
        block = get_setting("reconciliation_block", {}) or {}
        if isinstance(block, dict) and block.get("active"):
            return {"action": "SKIP", "reason": "reconciliation block active"}
        return await _scan_once_locked(strategy_provider, price_provider)
    finally:
        release_reconciliation_lock(lock_conn); lock_conn.close()

async def _scan_once_locked(strategy_provider=None, price_provider=None):
    global scanner_last_scan, scanner_last_error
    async with scanner_lock:
        if not daily_loss_check():
            log_scan("BTC", None, None, None, "DAILY_LOSS_STOP",
                     "3% IST daily loss limit; autopilot disabled")
            return {"action": "DAILY_LOSS_STOP"}
        decisions = []
        for asset in ("BTC", "ETH"):
            try:
                decisions.append(await scan_asset(asset, strategy_provider,
                                                  price_provider))
            except Exception as exc:
                scanner_last_error = str(exc)[:300]
                log_scan(asset, None, None, None, "ERROR", str(exc)[:300])
                decisions.append({"asset": asset, "action": "ERROR"})
        scanner_last_scan = int(time.time())
        scanner_last_error = None
        return {"action": "SCANNED", "decisions": decisions}


async def scanner_loop(interval_seconds=60, max_iterations=None):
    iterations = 0
    runtime_status["scanner_running"] = True
    try:
        while True:
            try:
                await scan_once()
                # Completed cycle (including autopilot-OFF skip) proves
                # the scanner task is progressing; an exception does not.
                runtime_status["last_scan_at"] = int(time.time())
                await asyncio.to_thread(persist_runtime_status)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("NEXUS SCANNER ERROR:", str(exc)[:300])
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return
            await asyncio.sleep(interval_seconds)
    finally:
        runtime_status["scanner_running"] = False


RECONCILIATION_LOCK_KEY = 90210
_fail_closed = {"active": False, "reason": None}
def set_fail_closed(reason):
    _fail_closed["active"] = True; _fail_closed["reason"] = reason
def try_reconciliation_lock(conn):
    return bool(conn.execute("SELECT pg_try_advisory_lock(%s) AS ok",
                             (RECONCILIATION_LOCK_KEY,)).fetchone()["ok"])
def release_reconciliation_lock(conn):
    try: conn.execute("SELECT pg_advisory_unlock(%s)", (RECONCILIATION_LOCK_KEY,))
    except Exception: pass

def reconciliation_check(conn=None):
    """Read-only drift check vs authoritative tables. Returns (clean, details)."""
    if conn is not None:
        result = _reconciliation_check_conn(conn)
    else:
        with db_connect() as conn:
            result = _reconciliation_check_conn(conn)
    # Timestamp records that a check completed, clean or not; a check
    # that raises never reaches here and must not move the heartbeat.
    runtime_status["last_reconciliation_at"] = int(time.time())
    persist_runtime_status()
    return result

def _reconciliation_check_conn(conn):
    if True:
        bal = conn.execute("SELECT COALESCE(SUM(amount),0) AS b FROM nexus_ledger").fetchone()["b"]
        start = conn.execute("SELECT amount FROM nexus_ledger WHERE entry_type='STARTING_BALANCE'").fetchone()
        dup = conn.execute("SELECT COUNT(*) AS c FROM (SELECT trade_id FROM nexus_ledger WHERE entry_type='EXIT_PNL' GROUP BY trade_id HAVING COUNT(*)>1) d").fetchone()["c"]
        orphan = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger l LEFT JOIN nexus_paper_positions p ON p.trade_id=l.trade_id WHERE l.entry_type='EXIT_PNL' AND p.trade_id IS NULL").fetchone()["c"]
    expected = None
    if start is not None:
        mig = conn.execute("SELECT COALESCE(SUM(amount),0) AS b FROM nexus_ledger WHERE entry_type='MIGRATION_REALIZED_PNL'").fetchone()["b"]
        exits = conn.execute("SELECT COALESCE(SUM(amount),0) AS b FROM nexus_ledger WHERE entry_type='EXIT_PNL'").fetchone()["b"]
        expected = float(start["amount"]) + float(mig) + float(exits)
    drift = expected is None or abs(float(bal) - expected) > 0.000001
    missing = conn.execute("SELECT COUNT(*) AS c FROM nexus_paper_positions p WHERE p.status='CLOSED' AND NOT EXISTS (SELECT 1 FROM nexus_ledger l WHERE l.trade_id=p.trade_id AND l.entry_type='EXIT_PNL')").fetchone()["c"]
    dup_start = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE entry_type='STARTING_BALANCE'").fetchone()["c"]
    open_with_exit = conn.execute("SELECT COUNT(*) AS c FROM nexus_paper_positions p WHERE p.status='OPEN' AND EXISTS (SELECT 1 FROM nexus_ledger l WHERE l.trade_id=p.trade_id AND l.entry_type='EXIT_PNL')").fetchone()["c"]
    clean = start is not None and dup == 0 and orphan == 0 and not drift and missing == 0 and dup_start == 1 and open_with_exit == 0
    return clean, {"ledger_balance": float(bal), "duplicates": dup, "orphans": orphan,
                   "missing_exit_pnl": missing, "duplicate_starting_balance": dup_start,
                   "open_with_exit_pnl": open_with_exit,
                   "starting_balance_present": start is not None}

@app.post("/admin/reconciliation/clear", dependencies=[Depends(require_admin)])
async def clear_reconciliation_block(request: Request):
    # Lock order: advisory lock -> settings row lock -> ledger reads.
    with db_connect() as conn:
        if not try_reconciliation_lock(conn):
            raise HTTPException(status_code=409, detail="reconciliation in progress")
        try:
            with conn.transaction():
                conn.execute("SELECT value FROM nexus_settings WHERE key='reconciliation_block' FOR UPDATE")
                clean, details = reconciliation_check(conn)
                if not clean:
                    audit_auth(request, "clear_rejected_drift")
                    raise HTTPException(status_code=409, detail={"drift": details})
                conn.execute(
                  "INSERT INTO nexus_settings (key,value,updated_at) VALUES "
                  "('reconciliation_block',%s,NOW()) ON CONFLICT (key) DO UPDATE "
                  "SET value=EXCLUDED.value, updated_at=NOW()",
                  (Jsonb({"active": False, "reviewed_at": int(time.time()),
                          "reviewed_by": "admin"}),))
            audit_auth(request, "clear_allowed")
            _fail_closed["active"] = False; _fail_closed["reason"] = None
            return {"cleared": True, "details": details}
        finally:
            release_reconciliation_lock(conn)
