"""Phase 2.1 deterministic validation. Isolated test DB only."""
import asyncio, json, os, sys, time
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")
STATE = {"starting_balance": 1000.0, "realized_pnl": 0.0, "positions": {},
         "trades": [], "next_id": 1}

@pytest.fixture(scope="module")
def m(tmp_path_factory):
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg21")))
    url = server.get_uri()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE TABLE nexus_paper_state (id INTEGER PRIMARY KEY,"
                     " state JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
        conn.execute("INSERT INTO nexus_paper_state VALUES (1,%s,NOW())",
                     (json.dumps(STATE),))
    os.environ["DATABASE_URL"] = url
    os.environ["NEXUS_ADMIN_TOKEN"] = "test-token-21"
    import main
    main.DATABASE_URL = url
    main.init_database(); main.run_v090_migration()
    main.paper_state = main.load_state()
    main.set_setting("autopilot_enabled", True)
    yield main
    server.cleanup()

@pytest.fixture(autouse=True)
def reset_state(m):
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
                     "positions": {}, "trades": [], "next_id": 1}
    for a in ("BTC", "ETH"):
        m.reset_confirmation(a, 0)
    m.set_setting("autopilot_enabled", True)
    yield

def run(c): return asyncio.new_event_loop().run_until_complete(c)

def strat(candle, signal="WATCH_LONG"):
    async def p(asset):
        return {"signal": signal, "last_candle_time": candle,
                "entry_reference": 100.0, "stop_loss_reference": 99.0,
                "take_profit_reference": 102.0, "reason": "test"}
    return p

async def price100(asset): return 100.0
async def price_none(asset): return None

def test_stale_candle_rejected(m):
    old = int(time.time()) - 3600
    r = run(m.scan_asset("BTC", strat(old), price100))
    assert r["reason"] == "invalid timestamp"
    assert m.paper_state["positions"] == {}

def test_missing_price_rejected(m):
    run(m.scan_asset("BTC", strat(5000), price100))
    r = run(m.scan_asset("BTC", strat(5300), price_none))
    assert r["reason"] == "invalid data"
    assert m.paper_state["positions"] == {}

def test_eth_independence(m):
    run(m.scan_asset("BTC", strat(5600), price100))
    r = run(m.scan_asset("BTC", strat(5900), price100))
    assert r["action"] == "OPENED"
    run(m.scan_asset("ETH", strat(5600), price100))
    r = run(m.scan_asset("ETH", strat(5900), price100))
    assert r["action"] == "OPENED"
    assets = sorted(p["asset"] for p in m.paper_state["positions"].values())
    assert assets == ["BTC", "ETH"]

def pos(side="LONG"):
    return {"trade_id": 99, "asset": "BTC", "pair": "B-BTC_USDT", "side": side,
            "entry_price": 100.0, "quantity": 2.5, "stop_loss": 99.0,
            "take_profit": 102.0, "entry_fee": 0.125, "status": "OPEN"}

def test_sl_tp_collision_sl_first(m):
    # Valid LONG levels; candle high/low crossed BOTH in one candle.
    # Conservative documented rule: SL first.
    closed = m.evaluate_position_exit(pos(), 100.5, candle_high=103.0, candle_low=98.0)
    assert closed["close_reason"] == "STOP_LOSS"
    # Valid SHORT levels, both crossed: SL first.
    p = pos("SHORT"); p["stop_loss"] = 101.0; p["take_profit"] = 98.0
    closed = m.evaluate_position_exit(p, 99.5, candle_high=102.0, candle_low=97.0)
    assert closed["close_reason"] == "STOP_LOSS"

def test_deterministic_sl_and_tp(m):
    assert m.evaluate_position_exit(pos(), 98.0)["close_reason"] == "STOP_LOSS"
    assert m.evaluate_position_exit(pos(), 103.0)["close_reason"] == "TAKE_PROFIT"
    assert m.evaluate_position_exit(pos(), 100.5) is None

def test_fees_and_pnl(m):
    closed = m.evaluate_position_exit(pos(), 102.0)
    # gross = (102-100)*2.5 = 5.0; exit fee = 102*2.5*0.0005 = 0.1275
    assert closed["exit_fee"] == pytest.approx(0.1275)
    assert closed["entry_fee"] == pytest.approx(0.125)
    assert closed["realized_pnl"] == pytest.approx(5.0 - 0.1275 - 0.125)
    # unrealized via paper_pnl gross at 101 = 2.5
    assert m.paper_pnl(pos(), 101.0) == pytest.approx(2.5)

def test_auth_reenable_after_kill(m):
    from fastapi.testclient import TestClient
    m.set_setting("autopilot_enabled", False)
    c = TestClient(m.app, raise_server_exceptions=False)
    assert c.post("/autopilot/on").status_code == 401
    r = c.post("/autopilot/on", headers={"X-Admin-Token": "test-token-21"})
    assert r.status_code == 200
    # restore OFF for safety
    r = c.post("/autopilot/off", headers={"X-Admin-Token": "test-token-21"})
    assert r.status_code == 200
    assert not m.get_setting("autopilot_enabled", False)

def test_signals_alias_consistency(m, monkeypatch):
    async def fake_get_json(path):
        return [{"market": "BTCUSDT", "last_price": "100",
                 "change_24_hour": "5", "volume_24h": "1000"}]
    monkeypatch.setattr(m, "get_json", fake_get_json)
    from fastapi.testclient import TestClient
    c = TestClient(m.app, raise_server_exceptions=False)
    a = c.get("/signals"); b = c.get("/api/v1/signals")
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json()


def test_candle_timestamp_boundaries(m):
    now = 1_800_000_000
    assert m.normalize_candle_epoch(now - 300, now=now) == now - 300
    assert m.normalize_candle_epoch(now - 900, now=now) == now - 900
    assert m.normalize_candle_epoch(now - 901, now=now) is None
    assert m.normalize_candle_epoch(now + 3600, now=now) is None
    assert m.normalize_candle_epoch((now - 300) * 1000, now=now) == now - 300
    assert m.normalize_candle_epoch(None, now=now) is None
    assert m.normalize_candle_epoch("bad", now=now) is None
    assert m.normalize_candle_epoch(0, now=now) is None
    assert m.normalize_candle_epoch(-5, now=now) is None
    assert m.normalize_candle_epoch(True, now=now) is None

def test_invalid_timestamp_no_confirmation(m):
    for bad in (None, "bad", 0, -1, int(time.time()) + 3600):
        r = run(m.scan_asset("BTC", strat(bad), price100))
        assert r["reason"] == "invalid timestamp"
    assert m.load_confirmation("BTC")["confirmations"] == 0
    assert m.paper_state["positions"] == {}

def test_refresh_positions_monitor_sl_first_gap(m, monkeypatch):
    # Open LONG in isolated state; last price between levels, but latest
    # completed candle crossed BOTH SL and TP -> monitor must close SL first.
    p = pos(); p["trade_id"] = 7; p["mark_price"] = 100.5
    m.paper_state["positions"] = {"7": p}
    async def fake_market():
        return {"markets": [{"pair": "B-BTC_USDT", "last_price": 100.5}]}
    async def fake_candles(pair, count=2):
        return [{"time": 1, "open": 100.0, "high": 103.0, "low": 98.0,
                 "close": 100.5, "volume": 1.0}]
    monkeypatch.setattr(m, "get_futures_market_data", fake_market)
    monkeypatch.setattr(m, "get_futures_candles", fake_candles)
    monkeypatch.setattr(m, "save_state", lambda state: None)
    monkeypatch.setattr(m, "sync_closed_position", lambda closed: None)
    run(m.refresh_positions())
    assert m.paper_state["positions"] == {}
    assert m.paper_state["trades"][0]["close_reason"] == "STOP_LOSS"

def _monitor_case(m, monkeypatch, candles):
    p = pos(); p["trade_id"] = 7; p["mark_price"] = 100.5
    m.paper_state["positions"] = {"7": p}; m.paper_state["trades"] = []
    async def fake_market():
        return {"markets": [{"pair": "B-BTC_USDT", "last_price": 100.5}]}
    async def fake_candles(pair, count=2):
        if candles == "unavailable":
            raise RuntimeError("api down")
        return candles
    monkeypatch.setattr(m, "get_futures_market_data", fake_market)
    monkeypatch.setattr(m, "get_futures_candles", fake_candles)
    monkeypatch.setattr(m, "save_state", lambda state: None)
    monkeypatch.setattr(m, "sync_closed_position", lambda closed: None)
    run(m.refresh_positions())

def test_monitor_stale_candle_fallback(m, monkeypatch):
    old_ms = (int(time.time()) - 3600) * 1000
    _monitor_case(m, monkeypatch, [{"time": old_ms, "high": 103.0, "low": 98.0}])
    assert "7" in m.paper_state["positions"]  # last price only: no close

def test_monitor_invalid_high_low_fallback(m, monkeypatch):
    fresh_ms = int(time.time()) * 1000
    _monitor_case(m, monkeypatch, [{"time": fresh_ms, "high": 98.0, "low": 103.0}])
    assert "7" in m.paper_state["positions"]

def test_monitor_unavailable_candle_fallback(m, monkeypatch):
    _monitor_case(m, monkeypatch, "unavailable")
    assert "7" in m.paper_state["positions"]

def test_monitor_fresh_candle_sl_first(m, monkeypatch):
    fresh_ms = (int(time.time()) - 300) * 1000
    _monitor_case(m, monkeypatch, [{"time": fresh_ms, "high": 103.0, "low": 98.0}])
    assert m.paper_state["positions"] == {}
    assert m.paper_state["trades"][0]["close_reason"] == "STOP_LOSS"

def test_monitor_bool_high_fallback(m, monkeypatch):
    fresh_ms = int(time.time()) * 1000
    _monitor_case(m, monkeypatch, [{"time": fresh_ms, "high": True, "low": 98.0}])
    assert "7" in m.paper_state["positions"]

def test_monitor_bool_low_fallback(m, monkeypatch):
    fresh_ms = int(time.time()) * 1000
    _monitor_case(m, monkeypatch, [{"time": fresh_ms, "high": 103.0, "low": False}])
    assert "7" in m.paper_state["positions"]
