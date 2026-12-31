import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from migration_logic import (ist_trading_day, next_confirmation,
                             opening_ledger_entries, reconcile_ledger)


def test_opening_entries_separate_and_reconcile_to_live_account():
    # Verified live v0.8.0 account, 31 Dec 2026 read-only check.
    entries = opening_ledger_entries(1000.0, -3.272368)
    assert [e["entry_type"] for e in entries] == [
        "STARTING_BALANCE", "MIGRATION_REALIZED_PNL"]
    ok, msg = reconcile_ledger(entries, Decimal("996.727632"))
    assert ok, msg


def test_reconciliation_rejects_fee_double_count():
    entries = opening_ledger_entries(1000.0, -3.272368)
    entries.append({"entry_type": "ENTRY_FEE", "amount": Decimal("-0.348256"),
                    "balance_after": Decimal("996.379376")})
    ok, _ = reconcile_ledger(entries, Decimal("996.727632"))
    assert not ok


def test_ist_day_boundary():
    # 19:00 UTC = 00:30 IST next day.
    assert str(ist_trading_day(datetime(2026, 12, 31, 19, 0,
                                        tzinfo=timezone.utc))) == "2027-01-01"
    assert str(ist_trading_day(datetime(2026, 12, 31, 18, 29,
                                        tzinfo=timezone.utc))) == "2026-12-31"


def test_two_candle_confirmation_and_duplicate_prevention():
    state = {"signal": "NO_TRADE", "confirmations": 0, "last_candle_time": None}
    state, confirmed = next_confirmation(state, "WATCH_LONG", 1000)
    assert not confirmed and state["confirmations"] == 1
    # Same candle again must not count twice.
    state, confirmed = next_confirmation(state, "WATCH_LONG", 1000)
    assert not confirmed and state["confirmations"] == 1
    state, confirmed = next_confirmation(state, "WATCH_LONG", 1300)
    assert confirmed and state["confirmations"] == 2


def test_neutral_and_opposite_reset():
    state = {"signal": "WATCH_LONG", "confirmations": 1, "last_candle_time": 1000}
    state, confirmed = next_confirmation(state, "NO_TRADE", 1300)
    assert not confirmed and state["confirmations"] == 0
    state = {"signal": "WATCH_LONG", "confirmations": 1, "last_candle_time": 1000}
    state, confirmed = next_confirmation(state, "WATCH_SHORT", 1300)
    assert not confirmed and state["confirmations"] == 1
    assert state["signal"] == "WATCH_SHORT"
