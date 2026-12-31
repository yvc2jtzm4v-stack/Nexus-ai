"""Pure v0.9.0 migration/ledger logic, testable without a database.

Paper trading only. No exchange credentials, no live orders.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def ist_trading_day(moment_utc: datetime):
    """Trading day in Asia/Kolkata for a UTC timestamp."""
    if moment_utc.tzinfo is None:
        moment_utc = moment_utc.replace(tzinfo=timezone.utc)
    return moment_utc.astimezone(IST).date()


def opening_ledger_entries(starting_balance, realized_pnl):
    """Starting balance and historical P&L as separate entries.

    Historical realised P&L is already net of entry+exit fees, so fees are
    not recorded again here.
    """
    start = Decimal(str(starting_balance))
    pnl = Decimal(str(realized_pnl))
    return [
        {"entry_type": "STARTING_BALANCE", "amount": start,
         "balance_after": start},
        {"entry_type": "MIGRATION_REALIZED_PNL", "amount": pnl,
         "balance_after": start + pnl},
    ]


def reconcile_ledger(entries, expected_balance):
    """Strict reconciliation: running balance and final total must match."""
    running = Decimal("0")
    for entry in entries:
        running += Decimal(str(entry["amount"]))
        if Decimal(str(entry["balance_after"])) != running:
            return False, f"balance_after mismatch at {entry['entry_type']}"
    if running != Decimal(str(expected_balance)):
        return False, f"final balance {running} != expected {expected_balance}"
    return True, "ok"


def next_confirmation(state, signal, candle_time, required=2):
    """Two consecutive completed candles with the same signal.

    state: dict(signal, confirmations, last_candle_time)
    Returns (new_state, confirmed). Duplicate candle timestamps never count
    twice; neutral/opposite signals reset the counter.
    """
    if candle_time is not None and candle_time == state.get("last_candle_time"):
        return state, False
    if signal not in ("WATCH_LONG", "WATCH_SHORT"):
        return {"signal": "NO_TRADE", "confirmations": 0,
                "last_candle_time": candle_time}, False
    if signal == state.get("signal"):
        count = int(state.get("confirmations", 0)) + 1
    else:
        count = 1
    new_state = {"signal": signal, "confirmations": count,
                 "last_candle_time": candle_time}
    return new_state, count >= required
