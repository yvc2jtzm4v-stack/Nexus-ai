
from __future__ import annotations

from typing import Any
import asyncio
import math
import statistics

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware


# =========================================================
# NEXUS AI CONFIGURATION
# =========================================================

BASE_URL = "https://api.coindcx.com"
PUBLIC_URL = "https://public.coindcx.com"
TIMEOUT = httpx.Timeout(15.0, connect=5.0)

VERSION = "0.3.0"
MARGIN_CURRENCY = "USDT"

app = FastAPI(
    title="NEXUS AI API",
    version=VERSION,
    description="Spot and Futures public market data. No order execution.",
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

async def request_json(url: str, params: dict | None = None) -> Any:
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
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


def safe_div(a: float, b: float) -> float:
    return a / b if b else 0.0


# =========================================================
# HEALTH
# =========================================================

@app.get("/")
async def root():
    return {
        "service": "NEXUS AI",
        "status": "running",
        "version": VERSION,
        "mode": "market_data_only",
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "nexus-ai-api",
        "version": VERSION,
    }


# =========================================================
# SPOT MARKET ENDPOINTS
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

    return {"count": len(rows), "markets": rows}


@app.get("/api/v1/ticker")
async def ticker(limit: int = Query(default=100, ge=1, le=5000)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected ticker response")

    return {
        "count": min(limit, len(data)),
        "tickers": data[:limit],
    }


@app.get("/api/v1/overview")
async def overview(limit: int = Query(default=10, ge=1, le=50)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected ticker response")

    rows = []

    for row in data:
        market = row.get("market")
        if not market:
            continue

        rows.append({
            "market": market,
            "last_price": to_float(row.get("last_price")),
            "change_24h": to_float(row.get("change_24_hour")),
            "volume_24h": to_float(row.get("volume")),
            "high_24h": to_float(row.get("high")),
            "low_24h": to_float(row.get("low")),
            "timestamp": row.get("timestamp"),
        })

    return {
        "source": "CoinDCX public Spot ticker",
        "market_count": len(rows),
        "gainers": sorted(
            rows, key=lambda x: x["change_24h"], reverse=True
        )[:limit],
        "losers": sorted(
            rows, key=lambda x: x["change_24h"]
        )[:limit],
    }


# =========================================================
# SPOT EXPERIMENTAL SIGNALS
# =========================================================

@app.get("/api/v1/signals")
async def signals(limit: int = Query(default=20, ge=1, le=100)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected ticker response")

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

        if price <= 0 or volume <= 0 or high <= low:
            continue

        position = (price - low) / (high - low)

        if position < 0 or position > 1:
            continue

        score = clamp(
            50 + clamp(change * 2.5, -30, 30)
            + (position - 0.5) * 20,
            0, 100,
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
            "range_position": round(position, 4),
            "score": round(score, 2),
            "signal": signal,
        })

    results.sort(key=lambda x: x["score"], reverse=True)

    return {
        "engine": "NEXUS AI Spot Signal Engine",
        "version": VERSION,
        "mode": "analysis_only",
        "market_count_scanned": len(results),
        "watch_long": [
            x for x in results if x["signal"] == "WATCH_LONG"
        ][:limit],
        "watch_short": [
            x for x in results if x["signal"] == "WATCH_SHORT"
        ][:limit],
        "neutral_count": sum(
            x["signal"] == "NEUTRAL" for x in results
        ),
        "notice": "Experimental indicators only. No orders are placed.",
    }


# =========================================================
# FUTURES ACTIVE INSTRUMENTS - USDT ONLY
# =========================================================

async def get_active_futures() -> list:
    data = await request_json(
        f"{BASE_URL}/exchange/v1/derivatives/futures/data/active_instruments",
        params={"margin_currency_short_name[]": MARGIN_CURRENCY},
    )

    if not isinstance(data, list):
        raise HTTPException(
            status_code=502,
            detail="Unexpected Futures instruments response",
        )

    return data


@app.get("/api/v1/futures/instruments")
async def futures_instruments():
    instruments = await get_active_futures()

    return {
        "source": "CoinDCX public Futures API",
        "margin_currency": MARGIN_CURRENCY,
        "count": len(instruments),
        "instruments": instruments,
        "mode": "market_data_only",
        "notice": "No account access or orders are enabled.",
    }


# =========================================================
# FUTURES MARKET DATA
# =========================================================

async def get_futures_market_data() -> dict:
    instruments, snapshot = await asyncio.gather(
        get_active_futures(),
        get_public_json(
            "/market_data/v3/current_prices/futures/rt"
        ),
    )

    if not isinstance(snapshot, dict):
        raise HTTPException(502, "Unexpected Futures price response")

    prices = snapshot.get("prices") or {}

    if not isinstance(prices, dict):
        raise HTTPException(502, "Invalid Futures prices data")

    rows = []

    for pair in instruments:
        item = prices.get(pair)

        if not isinstance(item, dict):
            continue

        rows.append({
            "pair": pair,
            "market": item.get("mkt") or pair,
            "last_price": to_float(item.get("ls")),
            "mark_price": to_float(item.get("mp")),
            "change_24h_percent": to_float(item.get("pc")),
            "volume_24h": to_float(item.get("v")),
            "high_24h": to_float(item.get("h")),
            "low_24h": to_float(item.get("l")),
            "funding_rate": to_float(item.get("fr")),
        })

    return {
        "instruments": instruments,
        "markets": rows,
        "active_count": len(instruments),
        "priced_count": len(rows),
        "margin_currency": MARGIN_CURRENCY,
    }


@app.get("/api/v1/futures/overview")
async def futures_overview(
    limit: int = Query(default=20, ge=1, le=500),
):
    data = await get_futures_market_data()

    rows = sorted(
        data["markets"],
        key=lambda x: x["volume_24h"],
        reverse=True,
    )

    return {
        "source": "CoinDCX public Futures market data",
        "margin_currency": MARGIN_CURRENCY,
        "active_instruments": data["active_count"],
        "priced_instruments": data["priced_count"],
        "markets": rows[:limit],
        "mode": "market_data_only",
        "notice": "Public Futures data only. No orders are placed.",
    }


# =========================================================
# FUTURES SIGNAL ENGINE V0.3
# =========================================================

def analyse_futures_row(row: dict, median_volume: float) -> dict:
    price = row["last_price"]
    mark = row["mark_price"]
    change = row["change_24h_percent"]
    volume = row["volume_24h"]
    high = row["high_24h"]
    low = row["low_24h"]
    funding = row["funding_rate"]

    warnings = []

    if price <= 0:
        warnings.append("INVALID_LAST_PRICE")

    if volume <= 0:
        warnings.append("INVALID_VOLUME")

    if high <= 0 or low <= 0 or high <= low:
        warnings.append("INVALID_HIGH_LOW")

    if warnings:
        return {
            **row,
            "signal": "DATA_INVALID",
            "data_quality": "INVALID",
            "warnings": warnings,
        }

    raw_position = (price - low) / (high - low)

    # Do not silently clamp an out-of-range price.
    if raw_position < 0 or raw_position > 1:
        warnings.append("PRICE_OUTSIDE_24H_RANGE")

    # Small tolerance for exchange data rounding.
    tolerance = 0.005

    if raw_position < -tolerance or raw_position > 1 + tolerance:
        return {
            **row,
            "range_position_raw": round(raw_position, 5),
            "signal": "DATA_INVALID",
            "data_quality": "INVALID",
            "warnings": warnings,
        }

    position = clamp(raw_position, 0, 1)

    # Momentum contribution: bounded to +/-25.
    momentum_component = math.tanh(change / 5.0) * 25

    # Position contribution: bounded to +/-10.
    range_component = (position - 0.5) * 20

    # Funding contribution: extreme positive funding
    # slightly penalizes longs; negative funding penalizes shorts.
    funding_component = clamp(-funding * 50000, -5, 5)

    raw_score = (
        50
        + momentum_component
        + range_component
        + funding_component
    )

    score = round(clamp(raw_score, 0, 100), 2)

    # Relative volume is context, not proof of direction.
    volume_ratio = (
        round(safe_div(volume, median_volume), 3)
        if median_volume > 0 else None
    )

    if volume_ratio is not None and volume_ratio < 0.25:
        warnings.append("LOW_RELATIVE_VOLUME")

    if mark > 0:
        mark_deviation_percent = (
            abs(mark - price) / price
        ) * 100
    else:
        mark_deviation_percent = None
        warnings.append("MISSING_MARK_PRICE")

    if (
        mark_deviation_percent is not None
        and mark_deviation_percent > 2
    ):
        warnings.append("MARK_LAST_PRICE_DIVERGENCE")

    if score >= 70:
        signal = "WATCH_LONG"
    elif score <= 30:
        signal = "WATCH_SHORT"
    else:
        signal = "NEUTRAL"

    # Do not promote weak-quality data to a directional signal.
    if warnings:
        signal = "REVIEW"

    return {
        **row,
        "range_position": round(position, 5),
        "range_position_raw": round(raw_position, 5),
        "momentum_component": round(momentum_component, 3),
        "range_component": round(range_component, 3),
        "funding_component": round(funding_component, 3),
        "score": score,
        "volume_ratio_vs_median": volume_ratio,
        "mark_deviation_percent": (
            round(mark_deviation_percent, 4)
            if mark_deviation_percent is not None else None
        ),
        "signal": signal,
        "data_quality": "REVIEW" if warnings else "OK",
        "warnings": warnings,
        "reason": (
            "Experimental momentum, range position, "
            "funding and relative volume analysis"
        ),
    }


@app.get("/api/v1/futures/signals")
async def futures_signals(
    limit: int = Query(default=20, ge=1, le=100),
):
    data = await get_futures_market_data()

    valid_volumes = [
        row["volume_24h"]
        for row in data["markets"]
        if row["volume_24h"] > 0
    ]

    median_volume = (
        statistics.median(valid_volumes)
        if valid_volumes else 0
    )

    analysed = [
        analyse_futures_row(row, median_volume)
        for row in data["markets"]
    ]

    valid = [
        row for row in analysed
        if row.get("data_quality") == "OK"
    ]

    review = [
        row for row in analysed
        if row.get("data_quality") == "REVIEW"
    ]

    invalid = [
        row for row in analysed
        if row.get("data_quality") == "INVALID"
    ]

    watch_long = sorted(
        [x for x in valid if x["signal"] == "WATCH_LONG"],
        key=lambda x: x["score"],
        reverse=True,
    )[:limit]

    watch_short = sorted(
        [x for x in valid if x["signal"] == "WATCH_SHORT"],
        key=lambda x: x["score"],
    )[:limit]

    neutral = [
        x for x in valid if x["signal"] == "NEUTRAL"
    ]

    return {
        "engine": "NEXUS AI Futures Signal Engine",
        "version": VERSION,
        "mode": "analysis_only",
        "margin_currency": MARGIN_CURRENCY,
        "active_instruments": data["active_count"],
        "priced_instruments": data["priced_count"],
        "market_count_scanned": len(analysed),
        "valid_count": len(valid),
        "review_count": len(review),
        "invalid_count": len(invalid),
        "watch_long": watch_long,
        "watch_short": watch_short,
        "neutral_count": len(neutral),
        "review_samples": review[:limit],
        "invalid_samples": invalid[:limit],
        "notice": (
            "Experimental indicators only. "
            "Scores are not win probabilities. "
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
        "api_version": VERSION,
        "backend": "online",
        "spot_market_data": True,
        "futures_market_data": True,
        "futures_signals": True,
        "margin_currency": MARGIN_CURRENCY,
        "paper_trading": False,
        "live_trading": False,
        "autopilot": False,
        "api_key_configured": False,
        "execution_enabled": False,
        "mode": "market_data_only",
    }
