
from __future__ import annotations

from typing import Any
import asyncio

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware


# =========================================================
# NEXUS AI - CONFIGURATION
# =========================================================

BASE_URL = "https://api.coindcx.com"
PUBLIC_URL = "https://public.coindcx.com"

TIMEOUT = httpx.Timeout(15.0, connect=5.0)

app = FastAPI(
    title="NEXUS AI API",
    version="0.2.0",
    description=(
        "NEXUS AI market intelligence API. "
        "Spot and Futures public market data only. "
        "No live trading enabled."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


# =========================================================
# COMMON HELPERS
# =========================================================

async def request_json(
    url: str,
    params: dict | None = None,
) -> Any:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response.json()

    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Market data unavailable: {str(exc)}",
        ) from exc


async def get_json(path: str) -> Any:
    return await request_json(f"{BASE_URL}{path}")


async def get_public_json(path: str) -> Any:
    return await request_json(f"{PUBLIC_URL}{path}")


def to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


# =========================================================
# HEALTH
# =========================================================

@app.get("/")
async def root():
    return {
        "service": "NEXUS AI",
        "status": "running",
        "version": "0.2.0",
        "mode": "market_data_only",
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "nexus-ai-api",
        "phase": 2,
    }


# =========================================================
# SPOT MARKET ENDPOINTS - EXISTING
# =========================================================

@app.get("/api/v1/markets")
async def markets():

    symbols, details = await asyncio.gather(
        get_json("/exchange/v1/markets"),
        get_json("/exchange/v1/markets_details"),
    )

    active = set(symbols if isinstance(symbols, list) else [])

    rows = []

    for item in details if isinstance(details, list) else []:

        symbol = item.get("symbol") or item.get("coindcx_name")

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
        "markets": rows,
    }


@app.get("/api/v1/ticker")
async def ticker(
    limit: int = Query(default=100, ge=1, le=5000)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            status_code=502,
            detail="Unexpected ticker response",
        )

    return {
        "count": min(limit, len(data)),
        "tickers": data[:limit],
    }


@app.get("/api/v1/overview")
async def overview(
    limit: int = Query(default=10, ge=1, le=50)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            status_code=502,
            detail="Unexpected ticker response",
        )

    normalized = []

    for row in data:

        normalized.append({
            "market": row.get("market"),
            "last_price": to_float(row.get("last_price")),
            "change_24h": to_float(row.get("change_24_hour")),
            "volume_24h": to_float(row.get("volume")),
            "high_24h": to_float(row.get("high")),
            "low_24h": to_float(row.get("low")),
            "timestamp": row.get("timestamp"),
        })

    valid = [
        item for item in normalized
        if item["market"]
    ]

    gainers = sorted(
        valid,
        key=lambda item: item["change_24h"],
        reverse=True,
    )[:limit]

    losers = sorted(
        valid,
        key=lambda item: item["change_24h"],
    )[:limit]

    return {
        "source": "CoinDCX public Spot ticker",
        "market_count": len(valid),
        "gainers": gainers,
        "losers": losers,
    }


# =========================================================
# SPOT EXPERIMENTAL SIGNALS - EXISTING
# =========================================================

@app.get("/api/v1/signals")
async def signals(
    limit: int = Query(default=20, ge=1, le=100)
):

    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(
            status_code=502,
            detail="Unexpected ticker response",
        )

    results = []

    for row in data:

        market = str(row.get("market") or "").upper()

        if not market.endswith("USDT"):
            continue

        price = to_float(row.get("last_price"))
        change = to_float(row.get("change_24_hour"))
        volume = to_float(row.get("volume"))
        high = to_float(row.get("high"))
        low = to_float(row.get("low"))

        if price <= 0 or high <= low or volume <= 0:
            continue

        range_position = clamp(
            (price - low) / (high - low),
            0,
            1,
        )

        momentum_points = clamp(change * 3, -30, 30)
        range_points = (range_position - 0.5) * 20

        score = round(
            clamp(50 + momentum_points + range_points, 0, 100),
            2,
        )

        if score >= 70:
            signal = "WATCH_LONG"
        elif score <= 30:
            signal = "WATCH_SHORT"
        else:
            signal = "NEUTRAL"

        results.append({
            "market": market,
            "price": price,
            "change_24h_percent": round(change, 4),
            "volume_24h": volume,
            "range_position": round(range_position, 4),
            "score": score,
            "signal": signal,
            "reason": "24h momentum and price-range position",
        })

    results.sort(
        key=lambda item: item["score"],
        reverse=True,
    )

    return {
        "engine": "NEXUS AI Spot Signal Engine",
        "version": "0.2.0",
        "mode": "analysis_only",
        "market_count_scanned": len(results),

        "watch_long": [
            item for item in results
            if item["signal"] == "WATCH_LONG"
        ][:limit],

        "watch_short": sorted(
            [
                item for item in results
                if item["signal"] == "WATCH_SHORT"
            ],
            key=lambda item: item["score"],
        )[:limit],

        "neutral_count": sum(
            1 for item in results
            if item["signal"] == "NEUTRAL"
        ),

        "notice": "Experimental indicators only. No orders are placed.",
    }


# =========================================================
# FUTURES - ACTIVE INSTRUMENTS
# =========================================================

async def get_active_futures(
    margin_currency: str = "USDT",
) -> list:

    if margin_currency not in ("USDT", "INR"):
        raise HTTPException(
            status_code=400,
            detail="Margin currency must be USDT or INR",
        )

    data = await request_json(
        f"{BASE_URL}/exchange/v1/derivatives/futures/data/active_instruments",
        params={
            "margin_currency_short_name[]": margin_currency,
        },
    )

    if not isinstance(data, list):
        raise HTTPException(
            status_code=502,
            detail="Unexpected Futures instruments response",
        )

    return data


@app.get("/api/v1/futures/instruments")
async def futures_instruments(
    margin_currency: str = Query(
        default="USDT",
        pattern="^(USDT|INR)$",
    )
):

    instruments = await get_active_futures(margin_currency)

    return {
        "source": "CoinDCX public Futures API",
        "margin_currency": margin_currency,
        "count": len(instruments),
        "instruments": instruments,
        "mode": "market_data_only",
        "notice": "No account access or orders are enabled.",
    }


# =========================================================
# FUTURES - LIVE MARKET OVERVIEW
# =========================================================

async def get_futures_market_data(
    margin_currency: str = "USDT",
) -> dict:

    instruments, snapshot = await asyncio.gather(
        get_active_futures(margin_currency),
        get_public_json(
            "/market_data/v3/current_prices/futures/rt"
        ),
    )

    if not isinstance(snapshot, dict):
        raise HTTPException(
            status_code=502,
            detail="Unexpected Futures price response",
        )

    prices = snapshot.get("prices") or {}

    if not isinstance(prices, dict):
        raise HTTPException(
            status_code=502,
            detail="Invalid Futures prices data",
        )

    rows = []

    for pair in instruments:

        item = prices.get(pair)

        if not isinstance(item, dict):
            continue

        last_price = to_float(item.get("ls"))
        mark_price = to_float(item.get("mp"))
        change = to_float(item.get("pc"))
        volume = to_float(item.get("v"))
        high = to_float(item.get("h"))
        low = to_float(item.get("l"))
        funding_rate = to_float(item.get("fr"))

        if last_price <= 0:
            continue

        rows.append({
            "pair": pair,
            "market": item.get("mkt") or pair,
            "last_price": last_price,
            "mark_price": mark_price,
            "change_24h_percent": change,
            "volume_24h": volume,
            "high_24h": high,
            "low_24h": low,
            "funding_rate": funding_rate,
        })

    return {
        "instruments": instruments,
        "markets": rows,
        "active_count": len(instruments),
        "priced_count": len(rows),
        "margin_currency": margin_currency,
    }


@app.get("/api/v1/futures/overview")
async def futures_overview(
    limit: int = Query(default=20, ge=1, le=500),
    margin_currency: str = Query(
        default="USDT",
        pattern="^(USDT|INR)$",
    ),
):

    data = await get_futures_market_data(margin_currency)

    rows = sorted(
        data["markets"],
        key=lambda item: item["volume_24h"],
        reverse=True,
    )

    return {
        "source": "CoinDCX public Futures market data",
        "margin_currency": margin_currency,
        "active_instruments": data["active_count"],
        "priced_instruments": data["priced_count"],
        "markets": rows[:limit],
        "mode": "market_data_only",
        "notice": "Public Futures data only. No orders are placed.",
    }


# =========================================================
# FUTURES - EXPERIMENTAL SIGNAL ENGINE
# =========================================================

@app.get("/api/v1/futures/signals")
async def futures_signals(
    limit: int = Query(default=20, ge=1, le=100),
    margin_currency: str = Query(
        default="USDT",
        pattern="^(USDT|INR)$",
    ),
):

    data = await get_futures_market_data(margin_currency)

    results = []

    for row in data["markets"]:

        price = row["last_price"]
        change = row["change_24h_percent"]
        volume = row["volume_24h"]
        high = row["high_24h"]
        low = row["low_24h"]
        funding = row["funding_rate"]

        if price <= 0 or volume <= 0:
            continue

        if high <= low:
            continue

        range_position = clamp(
            (price - low) / (high - low),
            0,
            1,
        )

        momentum_points = clamp(change * 3, -30, 30)

        range_points = (
            range_position - 0.5
        ) * 20

        score = round(
            clamp(
                50 + momentum_points + range_points,
                0,
                100,
            ),
            2,
        )

        if score >= 70:
            signal = "WATCH_LONG"

        elif score <= 30:
            signal = "WATCH_SHORT"

        else:
            signal = "NEUTRAL"

        results.append({
            "pair": row["pair"],
            "market": row["market"],
            "last_price": price,
            "mark_price": row["mark_price"],
            "change_24h_percent": round(change, 4),
            "volume_24h": volume,
            "funding_rate": funding,
            "range_position": round(range_position, 4),
            "score": score,
            "signal": signal,
            "reason": (
                "Experimental 24h momentum and "
                "price-range position"
            ),
        })

    results.sort(
        key=lambda item: item["score"],
        reverse=True,
    )

    watch_long = [
        item for item in results
        if item["signal"] == "WATCH_LONG"
    ][:limit]

    watch_short = sorted(
        [
            item for item in results
            if item["signal"] == "WATCH_SHORT"
        ],
        key=lambda item: item["score"],
    )[:limit]

    neutral_count = sum(
        1 for item in results
        if item["signal"] == "NEUTRAL"
    )

    return {
        "engine": "NEXUS AI Futures Signal Engine",
        "version": "0.2.0",
        "mode": "analysis_only",
        "margin_currency": margin_currency,
        "active_instruments": data["active_count"],
        "market_count_scanned": len(results),

        "watch_long": watch_long,
        "watch_short": watch_short,
        "neutral_count": neutral_count,

        "notice": (
            "Experimental indicators only. "
            "Not financial advice. "
            "No orders are placed."
        ),
    }


# =========================================================
# SYSTEM STATUS
# =========================================================

@app.get("/api/v1/system/status")
async def system_status():

    return {
        "project": "NEXUS AI",
        "api_version": "0.2.0",
        "backend": "online",
        "spot_market_data": True,
        "futures_market_data": True,
        "futures_signals": True,
        "paper_trading": False,
        "live_trading": False,
        "autopilot": False,
        "api_key_configured": False,
        "execution_enabled": False,
        "mode": "market_data_only",
    }
