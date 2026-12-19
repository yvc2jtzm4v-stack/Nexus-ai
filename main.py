
from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field
import asyncio
import math
import statistics
import time

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware


# =========================================================
# CONFIG
# =========================================================

BASE_URL = "https://api.coindcx.com"
PUBLIC_URL = "https://public.coindcx.com"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)

VERSION = "0.5.1"
MARGIN_CURRENCY = "USDT"

TEST_PAIRS = {
    "BTC": "B-BTC_USDT",
    "ETH": "B-ETH_USDT",
}

PAPER_STARTING_BALANCE = 1000.0
PAPER_MAX_RISK_PERCENT = 1.0
PAPER_MAX_LEVERAGE = 3
PAPER_FEE_RATE = 0.0005

app = FastAPI(
    title="NEXUS AI API",
    version=VERSION,
    description="Market intelligence and paper trading simulation only.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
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
            detail=f"Market data unavailable: {exc}",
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
        "mode": "paper_simulation_only",
    }


@app.get("/health")
async def health():
    return {"status": "ok", "version": VERSION}


# =========================================================
# SPOT MARKETS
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
async def ticker(limit: int = Query(100, ge=1, le=5000)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected ticker response")

    return {"count": min(limit, len(data)), "tickers": data[:limit]}


@app.get("/api/v1/overview")
async def overview(limit: int = Query(10, ge=1, le=50)):
    data = await get_json("/exchange/ticker")

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected ticker response")

    rows = []

    for row in data:
        if not row.get("market"):
            continue

        rows.append({
            "market": row.get("market"),
            "last_price": to_float(row.get("last_price")),
            "change_24h": to_float(row.get("change_24_hour")),
            "volume_24h": to_float(row.get("volume")),
            "high_24h": to_float(row.get("high")),
            "low_24h": to_float(row.get("low")),
            "timestamp": row.get("timestamp"),
        })

    return {
        "market_count": len(rows),
        "gainers": sorted(
            rows, key=lambda x: x["change_24h"], reverse=True
        )[:limit],
        "losers": sorted(
            rows, key=lambda x: x["change_24h"]
        )[:limit],
    }


@app.get("/api/v1/signals")
async def spot_signals(limit: int = Query(20, ge=1, le=100)):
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
        if not 0 <= position <= 1:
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
            "score": round(score, 2),
            "signal": signal,
        })

    results.sort(key=lambda x: x["score"], reverse=True)

    return {
        "engine": "NEXUS AI Spot Signal Engine",
        "version": VERSION,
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
        "mode": "analysis_only",
    }


# =========================================================
# FUTURES MARKET DATA
# =========================================================

async def get_active_futures() -> list:
    data = await request_json(
        f"{BASE_URL}/exchange/v1/derivatives/futures/data/active_instruments",
        params={"margin_currency_short_name[]": MARGIN_CURRENCY},
    )

    if not isinstance(data, list):
        raise HTTPException(502, "Unexpected Futures instruments response")

    return data


@app.get("/api/v1/futures/instruments")
async def futures_instruments():
    instruments = await get_active_futures()

    return {
        "count": len(instruments),
        "margin_currency": MARGIN_CURRENCY,
        "instruments": instruments,
    }


async def get_futures_market_data() -> dict:
    instruments, snapshot = await asyncio.gather(
        get_active_futures(),
        get_public_json("/market_data/v3/current_prices/futures/rt"),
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
    }


@app.get("/api/v1/futures/overview")
async def futures_overview(limit: int = Query(20, ge=1, le=500)):
    data = await get_futures_market_data()
    rows = sorted(
        data["markets"],
        key=lambda x: x["volume_24h"],
        reverse=True,
    )

    return {
        "active_instruments": data["active_count"],
        "priced_instruments": data["priced_count"],
        "markets": rows[:limit],
        "mode": "market_data_only",
    }


# =========================================================
# FUTURES SIGNAL ENGINE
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

    if price <= 0 or volume <= 0 or high <= low:
        return {
            **row,
            "signal": "DATA_INVALID",
            "data_quality": "INVALID",
        }

    raw_position = (price - low) / (high - low)

    if raw_position < -0.005 or raw_position > 1.005:
        return {
            **row,
            "signal": "DATA_INVALID",
            "data_quality": "INVALID",
        }

    position = clamp(raw_position, 0, 1)
    momentum = math.tanh(change / 5.0) * 25
    range_points = (position - 0.5) * 20
    funding_points = clamp(-funding * 50000, -5, 5)

    score = round(
        clamp(50 + momentum + range_points + funding_points, 0, 100),
        2,
    )

    volume_ratio = volume / median_volume if median_volume else None

    if volume_ratio is not None and volume_ratio < 0.25:
        warnings.append("LOW_RELATIVE_VOLUME")

    mark_deviation = (
        abs(mark - price) / price * 100 if mark > 0 else None
    )

    if mark_deviation is None:
        warnings.append("MISSING_MARK_PRICE")
    elif mark_deviation > 2:
        warnings.append("MARK_LAST_PRICE_DIVERGENCE")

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
            round(mark_deviation, 4)
            if mark_deviation is not None else None
        ),
        "signal": signal,
        "data_quality": "REVIEW" if warnings else "OK",
        "warnings": warnings,
    }


@app.get("/api/v1/futures/signals")
async def futures_signals(limit: int = Query(20, ge=1, le=100)):
    data = await get_futures_market_data()

    volumes = [
        x["volume_24h"]
        for x in data["markets"]
        if x["volume_24h"] > 0
    ]

    median_volume = statistics.median(volumes) if volumes else 0

    rows = [
        analyse_futures_row(x, median_volume)
        for x in data["markets"]
    ]

    valid = [x for x in rows if x.get("data_quality") == "OK"]
    review = [x for x in rows if x.get("data_quality") == "REVIEW"]

    return {
        "engine": "NEXUS AI Futures Signal Engine",
        "version": VERSION,
        "active_instruments": data["active_count"],
        "market_count_scanned": len(rows),
        "valid_count": len(valid),
        "review_count": len(review),
        "invalid_count": len(rows) - len(valid) - len(review),
        "watch_long": sorted(
            [x for x in valid if x["signal"] == "WATCH_LONG"],
            key=lambda x: x["score"],
            reverse=True,
        )[:limit],
        "watch_short": sorted(
            [x for x in valid if x["signal"] == "WATCH_SHORT"],
            key=lambda x: x["score"],
        )[:limit],
        "neutral_count": sum(
            x["signal"] == "NEUTRAL" for x in valid
        ),
        "review_samples": review[:limit],
        "mode": "analysis_only",
    }


# =========================================================
# CANDLES AND MULTI-TIMEFRAME STRATEGY
# =========================================================

async def get_futures_candles(
    pair: str,
    candle_count: int = 250,
) -> list[dict]:

    if pair not in TEST_PAIRS.values():
        raise HTTPException(400, "Only BTC and ETH test pairs are enabled")

    now = int(time.time())

    data = await request_json(
        f"{PUBLIC_URL}/market_data/candlesticks",
        params={
            "pair": pair,
            "from": now - candle_count * 300,
            "to": now,
            "resolution": "5",
            "pcode": "f",
        },
    )

    if not isinstance(data, dict) or data.get("s") != "ok":
        raise HTTPException(502, "Unexpected Futures candlestick response")

    raw = data.get("data", [])

    if not isinstance(raw, list):
        raise HTTPException(502, "Invalid candle data")

    unique = {}

    for item in raw:
        candle = {
            "time": int(to_float(item.get("time"))),
            "open": to_float(item.get("open")),
            "high": to_float(item.get("high")),
            "low": to_float(item.get("low")),
            "close": to_float(item.get("close")),
            "volume": to_float(item.get("volume")),
        }

        if (
            candle["time"] > 0
            and candle["open"] > 0
            and candle["low"] > 0
            and candle["high"] >= candle["low"]
            and candle["close"] > 0
        ):
            unique[candle["time"]] = candle

    current_bucket = int(time.time() // 300) * 300000

    candles = sorted(
        unique.values(),
        key=lambda x: x["time"],
    )

    candles = [
        x for x in candles
        if x["time"] < current_bucket
    ]

    return candles[-candle_count:]


def aggregate_15m(candles: list[dict]) -> list[dict]:
    groups = {}

    for candle in candles:
        bucket = candle["time"] // 900000 * 900000
        groups.setdefault(bucket, []).append(candle)

    result = []

    for bucket, group in sorted(groups.items()):
        group.sort(key=lambda x: x["time"])

        expected = [
            bucket,
            bucket + 300000,
            bucket + 600000,
        ]

        if [x["time"] for x in group] != expected:
            continue

        result.append({
            "time": bucket,
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
        })

    current_bucket = int(time.time() // 900) * 900000

    return [
        x for x in result
        if x["time"] < current_bucket
    ]


def calculate_ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = (
            value * multiplier
            + result * (1 - multiplier)
        )

    return result


def calculate_rsi(
    values: list[float],
    period: int = 14,
) -> float | None:

    if len(values) <= period:
        return None

    gains = []
    losses = []

    for i in range(1, len(values)):
        difference = values[i] - values[i - 1]
        gains.append(max(difference, 0))
        losses.append(max(-difference, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss

    return 100 - 100 / (1 + rs)


def calculate_atr(
    candles: list[dict],
    period: int = 14,
) -> float | None:

    if len(candles) <= period:
        return None

    ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))

    atr = sum(ranges[:period]) / period

    for value in ranges[period:]:
        atr = (
            atr * (period - 1) + value
        ) / period

    return atr


def analyse_timeframe(candles: list[dict]) -> dict:
    closes = [x["close"] for x in candles]

    fast = calculate_ema(closes, 9)
    slow = calculate_ema(closes, 21)
    rsi = calculate_rsi(closes, 14)
    atr = calculate_atr(candles, 14)

    if any(
        x is None for x in (fast, slow, rsi, atr)
    ):
        return {
            "ready": False,
            "candle_count": len(candles),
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
        "rsi_14": round(rsi, 2),
        "atr_14": atr,
        "trend": trend,
    }


def build_strategy_signal(a5: dict, a15: dict) -> dict:
    result = {
        "signal": "NO_TRADE",
        "reason": "Waiting for timeframe confirmation.",
        "entry_reference": None,
        "stop_loss_reference": None,
        "take_profit_reference": None,
        "planned_risk_reward": None,
    }

    if not a5.get("ready") or not a15.get("ready"):
        result["reason"] = "Insufficient candle history."
        return result

    rsi = a5["rsi_14"]

    if (
        a5["trend"] == "BULLISH"
        and a15["trend"] == "BULLISH"
        and 50 <= rsi <= 70
    ):
        signal = "WATCH_LONG"

    elif (
        a5["trend"] == "BEARISH"
        and a15["trend"] == "BEARISH"
        and 30 <= rsi <= 50
    ):
        signal = "WATCH_SHORT"

    else:
        return result

    entry = a5["close"]
    atr = a5["atr_14"]

    if atr <= 0:
        result["reason"] = "Invalid ATR."
        return result

    distance = atr * 1.5

    if signal == "WATCH_LONG":
        stop = entry - distance
        target = entry + distance * 2
    else:
        stop = entry + distance
        target = entry - distance * 2

    return {
        "signal": signal,
        "reason": "15m trend and 5m EMA/RSI confirmation.",
        "entry_reference": entry,
        "stop_loss_reference": stop,
        "take_profit_reference": target,
        "planned_risk_reward": 2.0,
    }


async def get_strategy(asset: str) -> dict:
    pair = TEST_PAIRS[asset]

    candles5 = await get_futures_candles(pair, 250)
    candles15 = aggregate_15m(candles5)

    a5 = analyse_timeframe(candles5)
    a15 = analyse_timeframe(candles15)

    strategy = build_strategy_signal(a5, a15)

    return {
        "pair": pair,
        "candles_5m": len(candles5),
        "candles_15m": len(candles15),
        "timeframe_5m": a5,
        "timeframe_15m": a15,
        **strategy,
    }


@app.get("/api/v1/futures/strategy/test")
async def strategy_test(
    asset: str = Query("BTC", pattern="^(BTC|ETH)$")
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
# PAPER TRADING ENGINE
# =========================================================

class PaperOpenRequest(BaseModel):
    asset: str = Field(default="BTC", pattern="^(BTC|ETH)$")
    risk_percent: float = Field(default=0.5, gt=0, le=1.0)
    leverage: int = Field(default=1, ge=1, le=3)


class PaperCloseRequest(BaseModel):
    trade_id: int = Field(gt=0)


paper_state = {
    "starting_balance": PAPER_STARTING_BALANCE,
    "realized_pnl": 0.0,
    "positions": {},
    "trades": [],
    "next_id": 1,
}

paper_lock = asyncio.Lock()


def paper_pnl(position: dict, price: float) -> float:
    direction = 1 if position["side"] == "LONG" else -1

    return (
        (price - position["entry_price"])
        * position["quantity"]
        * direction
    )


def paper_account() -> dict:
    used_margin = sum(
        p["margin"]
        for p in paper_state["positions"].values()
    )

    unrealized = sum(
        p.get("unrealized_pnl", 0.0)
        for p in paper_state["positions"].values()
    )

    balance = (
        PAPER_STARTING_BALANCE
        + paper_state["realized_pnl"]
    )

    equity = balance + unrealized

    return {
        "currency": "USDT",
        "starting_balance": PAPER_STARTING_BALANCE,
        "realized_pnl": round(
            paper_state["realized_pnl"], 6
        ),
        "unrealized_pnl": round(unrealized, 6),
        "equity": round(equity, 6),
        "available_balance": round(
            equity - used_margin, 6
        ),
        "used_margin": round(used_margin, 6),
        "open_positions": len(paper_state["positions"]),
        "closed_trades": len(paper_state["trades"]),
    }


async def refresh_paper_positions():
    if not paper_state["positions"]:
        return

    data = await get_futures_market_data()

    prices = {
        x["pair"]: x["last_price"]
        for x in data["markets"]
        if x["last_price"] > 0
    }

    async with paper_lock:
        for trade_id, position in list(
            paper_state["positions"].items()
        ):
            price = prices.get(position["pair"])

            if not price:
                continue

            position["mark_price"] = price

            gross_pnl = paper_pnl(position, price)

            estimated_exit_fee = (
                price
                * position["quantity"]
                * PAPER_FEE_RATE
            )

            # Entry fee + estimated exit fee included.
            position["unrealized_pnl"] = round(
                gross_pnl
                - estimated_exit_fee
                - position["entry_fee"],
                6,
            )

            if position["side"] == "LONG":
                stop_hit = price <= position["stop_loss"]
                target_hit = price >= position["take_profit"]
            else:
                stop_hit = price >= position["stop_loss"]
                target_hit = price <= position["take_profit"]

            if stop_hit or target_hit:
                reason = (
                    "STOP_LOSS" if stop_hit
                    else "TAKE_PROFIT"
                )

                exit_fee = (
                    price
                    * position["quantity"]
                    * PAPER_FEE_RATE
                )

                pnl = (
                    gross_pnl
                    - exit_fee
                    - position["entry_fee"]
                )

                closed = {
                    **position,
                    "exit_price": price,
                    "exit_fee": round(exit_fee, 6),
                    "realized_pnl": round(pnl, 6),
                    "status": "CLOSED",
                    "close_reason": reason,
                    "closed_at": int(time.time()),
                }

                paper_state["realized_pnl"] += pnl
                paper_state["trades"].insert(0, closed)

                del paper_state["positions"][trade_id]


@app.get("/api/v1/paper/status")
async def paper_status():
    await refresh_paper_positions()

    async with paper_lock:
        return {
            "engine": "NEXUS AI Paper Trading",
            "version": "1.1.0",
            "mode": "simulation_only",
            "storage": "in_memory_resets_on_restart",
            "execution_enabled": False,
            "live_trading": False,
            "account": paper_account(),
            "risk_rules": {
                "max_risk_per_trade_percent": PAPER_MAX_RISK_PERCENT,
                "max_leverage": PAPER_MAX_LEVERAGE,
                "allowed_assets": ["BTC", "ETH"],
            },
            "notice": (
                "Simulated trades only. Fees estimated; "
                "slippage and funding are not modelled."
            ),
        }


@app.get("/api/v1/paper/positions")
async def paper_positions():
    await refresh_paper_positions()

    async with paper_lock:
        return {
            "positions": list(
                paper_state["positions"].values()
            ),
            "account": paper_account(),
        }


@app.get("/api/v1/paper/trades")
async def paper_trades(
    limit: int = Query(50, ge=1, le=200)
):
    async with paper_lock:
        return {
            "trades": paper_state["trades"][:limit],
            "account": paper_account(),
        }


@app.post("/api/v1/paper/open")
async def paper_open(request: PaperOpenRequest):
    asset = request.asset

    strategy = await get_strategy(asset)
    signal = strategy["signal"]

    if signal not in ("WATCH_LONG", "WATCH_SHORT"):
        raise HTTPException(
            409,
            detail={
                "message": "No confirmed setup. Position not opened.",
                "signal": signal,
                "reason": strategy["reason"],
            },
        )

    entry = to_float(strategy["entry_reference"])
    stop = to_float(strategy["stop_loss_reference"])
    target = to_float(strategy["take_profit_reference"])

    distance = abs(entry - stop)

    if entry <= 0 or distance <= 0 or target <= 0:
        raise HTTPException(
            422,
            "Invalid strategy reference prices.",
        )

    async with paper_lock:
        if any(
            p["asset"] == asset
            for p in paper_state["positions"].values()
        ):
            raise HTTPException(
                409,
                "A position for this asset is already open.",
            )

        account = paper_account()

        risk_amount = (
            account["equity"]
            * request.risk_percent
            / 100
        )

        # Risk-based position sizing.
        raw_quantity = risk_amount / distance

        # Round quantity first, then recalculate all values.
        quantity = round(raw_quantity, 8)

        if quantity <= 0:
            raise HTTPException(
                422,
                "Calculated position quantity is too small.",
            )

        notional = quantity * entry
        margin = notional / request.leverage
        entry_fee = notional * PAPER_FEE_RATE

        if margin + entry_fee > account["available_balance"]:
            raise HTTPException(
                409,
                "Insufficient virtual available balance.",
            )

        trade_id = paper_state["next_id"]
        paper_state["next_id"] += 1

        position = {
            "trade_id": trade_id,
            "asset": asset,
            "pair": TEST_PAIRS[asset],
            "side": (
                "LONG" if signal == "WATCH_LONG"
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
            "risk_amount": round(risk_amount, 6),
            "entry_fee": round(entry_fee, 6),
            "unrealized_pnl": -round(entry_fee, 6),
            "status": "OPEN",
            "opened_at": int(time.time()),
            "strategy_reason": strategy["reason"],
        }

        paper_state["positions"][trade_id] = position

        return {
            "message": (
                "Paper position opened. No exchange order was sent."
            ),
            "position": position,
            "account": paper_account(),
            "execution_enabled": False,
            "live_trading": False,
        }


@app.post("/api/v1/paper/close")
async def paper_close(request: PaperCloseRequest):
    await refresh_paper_positions()

    async with paper_lock:
        position = paper_state["positions"].get(
            request.trade_id
        )

        if not position:
            raise HTTPException(
                404,
                "Open paper trade not found.",
            )

        exit_price = position["mark_price"]

        gross_pnl = paper_pnl(
            position,
            exit_price,
        )

        exit_fee = (
            exit_price
            * position["quantity"]
            * PAPER_FEE_RATE
        )

        pnl = (
            gross_pnl
            - exit_fee
            - position["entry_fee"]
        )

        closed = {
            **position,
            "exit_price": exit_price,
            "exit_fee": round(exit_fee, 6),
            "realized_pnl": round(pnl, 6),
            "status": "CLOSED",
            "close_reason": "MANUAL",
            "closed_at": int(time.time()),
        }

        paper_state["realized_pnl"] += pnl
        paper_state["trades"].insert(0, closed)

        del paper_state["positions"][request.trade_id]

        return {
            "message": (
                "Paper position closed. No exchange order was sent."
            ),
            "trade": closed,
            "account": paper_account(),
            "execution_enabled": False,
            "live_trading": False,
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
        "multi_timeframe_strategy": True,
        "strategy_test_pairs": ["BTC", "ETH"],
        "paper_trading": True,
        "paper_storage": "in_memory_resets_on_restart",
        "live_trading": False,
        "autopilot": False,
        "api_key_configured": False,
        "execution_enabled": False,
        "mode": "paper_simulation_only",
    }
