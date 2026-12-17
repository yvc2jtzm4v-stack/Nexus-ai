from __future__ import annotations

from typing import Any
import asyncio
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

BASE_URL = "https://api.coindcx.com"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)

app = FastAPI(
    title="NEXUS AI API",
    version="0.1.0",
    description="Phase 1 public-market-data API. No trading endpoints are enabled.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict to app/web origins before production.
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


async def get_json(path: str) -> Any:
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=TIMEOUT) as client:
            response = await client.get(path)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"CoinDCX market data unavailable: {exc}") from exc


@app.get("/health")
async def health():
    return {"status": "ok", "service": "nexus-ai-api", "phase": 1}


@app.get("/api/v1/markets")
async def markets():
    symbols, details = await asyncio.gather(
        get_json("/exchange/v1/markets"),
        get_json("/exchange/v1/markets_details"),
    )
    active = set(symbols if isinstance(symbols, list) else [])
    rows = [
        {
            "symbol": item.get("symbol") or item.get("coindcx_name"),
            "base": item.get("base_currency_short_name"),
            "quote": item.get("target_currency_short_name"),
            "name": item.get("target_currency_name"),
            "status": item.get("status"),
        }
        for item in (details if isinstance(details, list) else [])
        if (item.get("symbol") or item.get("coindcx_name")) in active
    ]
    return {"count": len(rows), "markets": rows}


@app.get("/api/v1/ticker")
async def ticker(limit: int = Query(default=100, ge=1, le=5000)):
    data = await get_json("/exchange/ticker")
    if not isinstance(data, list):
        raise HTTPException(status_code=502, detail="Unexpected ticker response")
    return {"count": min(limit, len(data)), "tickers": data[:limit]}


@app.get("/api/v1/overview")
async def overview(limit: int = Query(default=10, ge=1, le=50)):
    data = await get_json("/exchange/ticker")
    if not isinstance(data, list):
        raise HTTPException(status_code=502, detail="Unexpected ticker response")

    def number(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    normalized = []
    for row in data:
        normalized.append({
            "market": row.get("market"),
            "last_price": number(row.get("last_price")),
            "change_24h": number(row.get("change_24_hour")),
            "volume_24h": number(row.get("volume")),
            "high_24h": number(row.get("high")),
            "low_24h": number(row.get("low")),
            "timestamp": row.get("timestamp"),
        })

    valid = [r for r in normalized if r["market"]]
    gainers = sorted(valid, key=lambda r: r["change_24h"], reverse=True)[:limit]
    losers = sorted(valid, key=lambda r: r["change_24h"])[:limit]
    return {
        "source": "CoinDCX public ticker",
        "market_count": len(valid),
        "gainers": gainers,
        "losers": losers,
    }
    
def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


@app.get("/api/v1/signals")
async def signals(limit: int = Query(default=20, ge=1, le=100)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(status_code=502, detail="Unexpected ticker response")

    results = []

    for row in data:
        market = str(row.get("market") or "").upper()

        if not market.endswith("USDT"):
            continue

        try:
            price = float(row.get("last_price") or 0)
            change = float(row.get("change_24_hour") or 0)
            volume = float(row.get("volume") or 0)
            high = float(row.get("high") or 0)
            low = float(row.get("low") or 0)
        except (TypeError, ValueError):
            continue

        if price <= 0 or high <= low or volume <= 0:
            continue

        range_position = clamp((price - low) / (high - low), 0, 1)
        momentum_points = clamp(change * 3, -30, 30)
        range_points = (range_position - 0.5) * 20
        score = round(clamp(50 + momentum_points + range_points, 0, 100), 2)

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
            "reason": "24h momentum and 24h price-range position",
        })

    results.sort(key=lambda item: item["score"], reverse=True)

    return {
        "engine": "NEXUS AI Signal Engine",
        "version": "0.1.0",
        "mode": "analysis_only",
        "market_count_scanned": len(results),
        "watch_long": [
            item for item in results if item["signal"] == "WATCH_LONG"
        ][:limit],
        "watch_short": sorted(
            [item for item in results if item["signal"] == "WATCH_SHORT"],
            key=lambda item: item["score"]
        )[:limit],
        "neutral_count": sum(
            1 for item in results if item["signal"] == "NEUTRAL"
        ),
        "notice": "Experimental indicators only. No orders are placed."
    }

