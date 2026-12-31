"""Phase 3 scanner tests against real PostgreSQL. Paper only, fake market."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

STATE = {"starting_balance": 1000.0, "realized_pnl": 0.0, "positions": {},
         "trades": [], "next_id": 1}


@pytest.fixture(scope="module")
def main_mod(tmp_path_factory):
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg3")))
    url = server.get_uri()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE TABLE nexus_paper_state (id INTEGER PRIMARY KEY,"
                     " state JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL"
                     " DEFAULT NOW())")
        conn.execute("INSERT INTO nexus_paper_state VALUES (1,%s,NOW())",
                     (json.dumps(STATE),))
    os.environ["DATABASE_URL"] = url
    os.environ["NEXUS_ADMIN_TOKEN"] = "test-token"
    import main
    main.DATABASE_URL = url
    main.init_database()
    main.run_v090_migration()
    main.paper_state = main.load_state()
    yield main
    server.cleanup()


def strategy(signal="WATCH_LONG", candle=1000, entry=100.0, stop=99.0,
             target=102.0):
    async def provider(asset):
        if asset == "ETH":
            return {"signal": "NO_TRADE", "last_candle_time": candle,
                    "entry_reference": None, "stop_loss_reference": None,
                    "take_profit_reference": None, "reason": "neutral"}
        return {"signal": signal, "last_candle_time": candle,
                "entry_reference": entry, "stop_loss_reference": stop,
                "take_profit_reference": target, "reason": "test signal"}
    return provider


async def price(asset):
    return 100.0


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_autopilot_off_no_entries(main_mod):
    main_mod.set_setting("autopilot_enabled", False)
    result = run(main_mod.scan_once(strategy(), price))
    assert result["reason"] == "autopilot OFF"
    assert main_mod.paper_state["positions"] == {}


def test_confirmation_flow_and_single_entry(main_mod):
    main_mod.set_setting("autopilot_enabled", True)
    r1 = run(main_mod.scan_once(strategy(candle=1000), price))
    assert r1["decisions"][0]["action"] == "CONFIRMING"
    assert main_mod.paper_state["positions"] == {}
    # Same candle repeated: no duplicate confirmation.
    r2 = run(main_mod.scan_once(strategy(candle=1000), price))
    assert r2["decisions"][0]["reason"] == "duplicate candle"
    # Second distinct candle: exactly one entry.
    r3 = run(main_mod.scan_once(strategy(candle=1300), price))
    assert r3["decisions"][0]["action"] == "OPENED"
    assert len(main_mod.paper_state["positions"]) == 1
    pos = list(main_mod.paper_state["positions"].values())[0]
    assert pos["leverage"] == 1
    assert pos["risk_amount"] == pytest.approx(2.5)  # 0.25% of 1000


def test_existing_position_no_duplicate(main_mod):
    run(main_mod.scan_once(strategy(candle=1600), price))
    r = run(main_mod.scan_once(strategy(candle=1900), price))
    assert r["decisions"][0]["reason"] == "position already open"
    assert len(main_mod.paper_state["positions"]) == 1


def test_neutral_reset_and_api_failure(main_mod):
    # Close the open position via sync path to free BTC.
    pos = list(main_mod.paper_state["positions"].values())[0]
    closed = {**pos, "exit_price": 102.0, "exit_fee": 0.1,
              "realized_pnl": 4.6, "close_reason": "TAKE_PROFIT",
              "closed_at": 2000, "status": "CLOSED"}
    main_mod.paper_state["positions"] = {}
    main_mod.paper_state["realized_pnl"] += 4.6
    main_mod.sync_closed_position(closed)
    # Ledger: 1000 + 4.6 exactly once, even if sync called again.
    main_mod.sync_closed_position(closed)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        total = conn.execute("SELECT SUM(amount) FROM nexus_ledger").fetchone()[0]
    assert float(total) == pytest.approx(1004.6)

    run(main_mod.scan_once(strategy(candle=2200), price))  # count 1
    r = run(main_mod.scan_once(strategy(signal="NO_TRADE", candle=2500), price))
    assert r["decisions"][0]["reason"] == "neutral reset"
    assert main_mod.load_confirmation("BTC")["confirmations"] == 0

    async def boom(asset):
        raise RuntimeError("api down")
    r = run(main_mod.scan_once(boom, price))
    assert r["decisions"][0]["action"] == "ERROR"  # scanner survives


def test_restart_confirmation_preserved(main_mod):
    run(main_mod.scan_once(strategy(candle=2800), price))
    state = main_mod.load_confirmation("BTC")
    assert state["confirmations"] == 1
    assert state["last_candle_time"] == 2800


def test_insufficient_balance_and_invalid_sltp(main_mod):
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DELETE FROM nexus_daily_state")
    main_mod.set_setting("autopilot_enabled", True)
    saved = main_mod.paper_state["starting_balance"]
    # Tiny SL distance => huge quantity/margin at 0.25% risk => insufficient.
    r = run(main_mod.scan_once(
        strategy(candle=3100, entry=100.0, stop=99.99, target=100.02), price))
    assert r["decisions"][0]["reason"] == "insufficient balance"
    r = run(main_mod.scan_once(
        strategy(candle=3400, entry=100.0, stop=100.0, target=100.0), price))
    assert r["decisions"][0]["reason"] in ("invalid SL/TP", "invalid data")


def test_daily_loss_kill_switch(main_mod):
    main_mod.set_setting("autopilot_enabled", True)
    # Seed start-of-day equity far above current equity (>3% loss).
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).astimezone(main_mod.IST).date()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("INSERT INTO nexus_daily_state (day, start_equity) "
                     "VALUES (%s, 2000) ON CONFLICT (day) DO UPDATE "
                     "SET start_equity=2000, kill_switch=FALSE", (today,))
    r = run(main_mod.scan_once(strategy(candle=3700), price))
    assert r["action"] == "DAILY_LOSS_STOP"
    assert main_mod.get_setting("autopilot_enabled") is False


def test_concurrent_scans_one_position(main_mod):
    # Reset daily state and confirmation, autopilot on.
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DELETE FROM nexus_daily_state")
    main_mod.set_setting("autopilot_enabled", True)
    main_mod.reset_confirmation("BTC")
    main_mod.paper_state["positions"] = {}
    run(main_mod.scan_once(strategy(candle=4000), price))

    async def both():
        return await asyncio.gather(
            main_mod.scan_once(strategy(candle=4300), price),
            main_mod.scan_once(strategy(candle=4300), price))
    run(both())
    assert len(main_mod.paper_state["positions"]) == 1


def test_scanner_loop_schedule(main_mod):
    main_mod.set_setting("autopilot_enabled", False)
    run(main_mod.scanner_loop(interval_seconds=0.01, max_iterations=2))
