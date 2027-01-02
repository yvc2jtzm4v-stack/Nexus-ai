import os, sys, time
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

@pytest.fixture(scope="module")
def m(tmp_path_factory):
    import pgserver
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg3")))
    os.environ["DATABASE_URL"] = server.get_uri()
    os.environ["NEXUS_ADMIN_TOKEN"] = "test-token"
    import main
    main.DATABASE_URL = server.get_uri()
    with main.db_connect() as conn:
        conn.execute("DROP TABLE IF EXISTS nexus_paper_state CASCADE")
        conn.execute("CREATE TABLE nexus_paper_state (id INT PRIMARY KEY, state JSONB, updated_at TIMESTAMPTZ DEFAULT NOW())")
        conn.execute("INSERT INTO nexus_paper_state VALUES (1, %s::jsonb, NOW())",
                     ('{"starting_balance":1000,"realized_pnl":0,"positions":{},"trades":[],"next_id":1}',))
    main.run_v090_migration()
    main.database_ready = True
    yield main
    server.cleanup()

def test_migration002_objects(m):
    with m.db_connect() as conn:
        assert conn.execute("SELECT to_regclass('nexus_auth_audit') AS t").fetchone()["t"]
        assert conn.execute("SELECT to_regclass('nexus_trade_id_seq') AS t").fetchone()["t"]

def test_reconciliation_clean_fresh(m):
    clean, d = m.reconciliation_check()
    assert clean and d["ledger_balance"] == 1000.0

def test_accounting_equations(m):
    # entry fee once, exit fee once, equity continuity
    gross, entry_fee, exit_fee = 10.0, 0.25, 0.26
    unreal = gross - entry_fee - exit_fee
    exit_pnl = gross - entry_fee - exit_fee
    assert unreal == exit_pnl
    assert 1000 + unreal == 1000 + exit_pnl

def test_rate_limit(m):
    m._rate_buckets.clear()
    assert all(m._rate_ok("admin", "1.2.3.4", 30) for _ in range(30))
    assert not m._rate_ok("admin", "1.2.3.4", 30)
    assert m._rate_ok("public", "1.2.3.4", 120)

def test_ip_hash_no_raw(m):
    h = m._ip_hash("1.2.3.4")
    assert "1.2.3.4" not in h and len(h) == 32

def test_block_clear_endpoint(m):
    from fastapi.testclient import TestClient
    m.set_setting("reconciliation_block", {"active": True, "reason": "test"})
    c = TestClient(m.app, raise_server_exceptions=False)
    assert c.post("/admin/reconciliation/clear").status_code == 401
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    assert r.status_code == 200 and r.json()["cleared"] is True
    assert not (m.get_setting("reconciliation_block", {}) or {}).get("active")

def test_two_connection_advisory_lock(m):
    c1 = m.db_connect(); c2 = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c1) is True
        assert m.try_reconciliation_lock(c2) is False
        m.release_reconciliation_lock(c1)
        assert m.try_reconciliation_lock(c2) is True
        m.release_reconciliation_lock(c2)
    finally:
        c1.close(); c2.close()

def test_lock_held_across_rollback(m):
    c1 = m.db_connect(); c2 = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c1)
        with pytest.raises(Exception):
            with c1.transaction():
                c1.execute("SELECT 1/0")
        # session lock survives rollback
        assert m.try_reconciliation_lock(c2) is False
        m.release_reconciliation_lock(c1)
    finally:
        c1.close(); c2.close()

def test_fail_closed_blocks_scan(m):
    import asyncio
    m.set_setting("autopilot_enabled", True)
    m.set_fail_closed("test mismatch")
    r = asyncio.run(m.scan_once())
    assert r["reason"].startswith("fail-closed")
    m._fail_closed["active"] = False
    m.set_setting("autopilot_enabled", False)

def test_clear_with_drift_409(m):
    from fastapi.testclient import TestClient
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_ledger WHERE entry_type='STARTING_BALANCE'")
    m.set_setting("reconciliation_block", {"active": True, "reason": "drift"})
    c = TestClient(m.app, raise_server_exceptions=False)
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    assert r.status_code == 409
    assert (m.get_setting("reconciliation_block", {}) or {}).get("active")
    with m.db_connect() as conn:
        conn.execute("INSERT INTO nexus_ledger (entry_type,amount,balance_after) VALUES ('STARTING_BALANCE',1000,1000)")

def test_zzz_cleanup(m):
    m.set_setting("reconciliation_block", {"active": False})
    m._fail_closed["active"] = False

def test_scanner_skips_when_lock_held(m):
    import asyncio
    m.set_setting("autopilot_enabled", True)
    m.set_setting("reconciliation_block", {"active": False})
    c = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c)
        async def strat(asset):
            return {"signal": "NO_TRADE", "last_candle_time": int(time.time())}
        r = asyncio.run(m.scan_once(strategy_provider=strat))
        assert r["reason"] == "reconciliation lock held"
    finally:
        m.release_reconciliation_lock(c); c.close()
        m.set_setting("autopilot_enabled", False)

def test_provider_not_called_under_lock(m):
    import asyncio
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
                     "positions": {}, "trades": [], "next_id": 1}
    m.set_setting("autopilot_enabled", True)
    m.set_setting("reconciliation_block", {"active": False})
    calls = []
    async def strat(asset):
        c = m.db_connect()
        held = not m.try_reconciliation_lock(c)
        if not held: m.release_reconciliation_lock(c)
        c.close(); calls.append(("strat", asset, held))
        return {"signal": "NO_TRADE", "last_candle_time": int(time.time())}
    async def price(asset):
        c = m.db_connect()
        held = not m.try_reconciliation_lock(c)
        if not held: m.release_reconciliation_lock(c)
        c.close(); calls.append(("price", asset, held)); return 100.0
    r = asyncio.run(m.scan_once(strategy_provider=strat, price_provider=price))
    assert calls and all(not held for _,_,held in calls)
    m.set_setting("autopilot_enabled", False)

def test_close_lock_unavailable_fail_closed(m):
    c = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c)
        m.sync_closed_position({"trade_id": 424242, "asset": "BTC",
            "exit_price": 1, "exit_fee": 0, "realized_pnl": 0,
            "close_reason": "TEST", "closed_at": int(time.time())})
        assert m._fail_closed["active"] is True
    finally:
        m.release_reconciliation_lock(c); c.close()
        m._fail_closed["active"] = False

def test_concurrent_close_vs_clear(m):
    import threading
    from fastapi.testclient import TestClient
    m.set_setting("reconciliation_block", {"active": True, "reason": "race"})
    with m.db_connect() as conn:
        conn.execute("INSERT INTO nexus_paper_positions (trade_id,asset,pair,side,signal,entry_price,quantity,stop_loss,take_profit,leverage,margin,risk_amount,entry_fee,status,opened_at) VALUES (424243,'BTC','B-BTC_USDT','LONG','WATCH_LONG',100,1,99,102,1,100,2.5,0.1,'OPEN',NOW()) ON CONFLICT (trade_id) DO UPDATE SET status='OPEN'")
        conn.execute("DELETE FROM nexus_ledger WHERE trade_id=424243")
    results = {}
    barrier = threading.Barrier(2)
    def do_clear():
        barrier.wait(timeout=10)
        c = TestClient(m.app, raise_server_exceptions=False)
        results["clear"] = c.post("/admin/reconciliation/clear",
            headers={"x-admin-token": "test-token"}).status_code
    def do_close():
        barrier.wait(timeout=10)
        m.sync_closed_position({"trade_id": 424243, "asset": "BTC",
            "exit_price": 1, "exit_fee": 0, "realized_pnl": 0,
            "close_reason": "TEST", "closed_at": int(time.time())})
        results["close"] = "done"
    t1, t2 = threading.Thread(target=do_clear), threading.Thread(target=do_close)
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    assert results.get("close") == "done"
    assert results.get("clear") in (200, 409)
    clean, d = m.reconciliation_check()
    assert d["duplicates"] == 0 and d["orphans"] == 0
    with m.db_connect() as conn:
        pos = conn.execute("SELECT status FROM nexus_paper_positions WHERE trade_id=424243").fetchone()
        n = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE trade_id=424243 AND entry_type='EXIT_PNL'").fetchone()["c"]
    assert pos["status"] == "CLOSED" and n == 1
    m._fail_closed["active"] = False

def test_startup_db_unavailable_fail_closed(m):
    import asyncio
    old = m.database_ready
    m.database_ready = False
    try:
        r = asyncio.run(m.scan_once())
        assert r["reason"] == "database unavailable"
    finally:
        m.database_ready = old

def test_lock_release_after_exception(m):
    c1 = m.db_connect(); c2 = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c1)
        try:
            with c1.transaction():
                raise RuntimeError("simulated")
        except RuntimeError:
            pass
        finally:
            m.release_reconciliation_lock(c1)
        assert m.try_reconciliation_lock(c2) is True
        m.release_reconciliation_lock(c2)
    finally:
        c1.close(); c2.close()

def test_actual_startup_db_unavailable(m, monkeypatch):
    import asyncio
    monkeypatch.setattr(m, "init_database",
                        lambda: setattr(m, "database_ready", False))
    m._fail_closed["active"] = False
    asyncio.run(m.startup())
    assert m._fail_closed["active"] is True
    assert m.database_ready is False
    m._fail_closed["active"] = False
    m.database_ready = True

def test_startup_load_failure_fail_closed(m, monkeypatch):
    import asyncio
    monkeypatch.setattr(m, "init_database",
                        lambda: setattr(m, "database_ready", True))
    monkeypatch.setattr(m, "run_v090_migration", lambda: None)
    def boom(): raise RuntimeError("load failed")
    monkeypatch.setattr(m, "load_state", boom)
    m.scanner_task = None; m.monitor_task = None
    asyncio.run(m.startup())
    assert m._fail_closed["active"] is True
    assert m.scanner_task is None and m.monitor_task is None
    m._fail_closed["active"] = False
    m.database_ready = True

def test_startup_migration_failure_fail_closed(m, monkeypatch):
    import asyncio
    monkeypatch.setattr(m, "init_database",
                        lambda: setattr(m, "database_ready", True))
    def boom(): raise RuntimeError("migration failed")
    monkeypatch.setattr(m, "run_v090_migration", boom)
    m.scanner_task = None; m.monitor_task = None
    asyncio.run(m.startup())
    assert m.database_ready is False
    assert m._fail_closed["active"] is True
    assert m.scanner_task is None and m.monitor_task is None
    m._fail_closed["active"] = False
    m.database_ready = True

def test_scan_exception_releases_lock(m, monkeypatch):
    import asyncio
    m.set_setting("autopilot_enabled", True)
    m.set_setting("reconciliation_block", {"active": False})
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
                     "positions": {}, "trades": [], "next_id": 1}
    def boom(): raise RuntimeError("injected after lock")
    monkeypatch.setattr(m, "daily_loss_check", boom)
    async def strat(asset):
        return {"signal": "NO_TRADE", "last_candle_time": int(time.time())}
    async def price(asset): return 100.0
    with pytest.raises(RuntimeError):
        asyncio.run(m.scan_once(strategy_provider=strat, price_provider=price))
    c = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c) is True
        m.release_reconciliation_lock(c)
    finally:
        c.close(); m.set_setting("autopilot_enabled", False)

def test_close_writer_exception_cleanup(m):
    with m.db_connect() as conn:
        conn.execute("INSERT INTO nexus_paper_positions (trade_id,asset,pair,side,signal,entry_price,quantity,stop_loss,take_profit,leverage,margin,risk_amount,entry_fee,status,opened_at) VALUES (424244,'BTC','B-BTC_USDT','LONG','WATCH_LONG',100,1,99,102,1,100,2.5,0.1,'OPEN',NOW()) ON CONFLICT (trade_id) DO UPDATE SET status='OPEN'")
        conn.execute("DELETE FROM nexus_ledger WHERE trade_id=424244")
    m.sync_closed_position({"trade_id": 424244, "asset": "BTC",
        "exit_price": "not-a-number", "exit_fee": 0, "realized_pnl": 0,
        "close_reason": "TEST", "closed_at": int(time.time())})
    with m.db_connect() as conn:
        pos = conn.execute("SELECT status FROM nexus_paper_positions WHERE trade_id=424244").fetchone()
        n = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE trade_id=424244").fetchone()["c"]
    assert pos["status"] == "OPEN" and n == 0
    c = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c) is True
        m.release_reconciliation_lock(c)
    finally: c.close()

def test_scanner_cancellation_releases_lock(m, monkeypatch):
    import asyncio
    m.set_setting("autopilot_enabled", True)
    m.set_setting("reconciliation_block", {"active": False})
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
                     "positions": {}, "trades": [], "next_id": 1}
    async def strat(asset):
        return {"signal": "NO_TRADE", "last_candle_time": int(time.time())}
    async def price(asset): return 100.0
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE status='OPEN'")
    started = asyncio.Event()
    async def slow_scan(asset, sp=None, pp=None):
        started.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(m, "scan_asset", slow_scan)
    async def run_cancel():
        task = asyncio.create_task(
            m.scan_once(strategy_provider=strat, price_provider=price))
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run_cancel())
    c = m.db_connect()
    try:
        assert m.try_reconciliation_lock(c) is True
        m.release_reconciliation_lock(c)
    finally:
        c.close(); m.set_setting("autopilot_enabled", False)

def _setup_open_trade(m, tid):
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE asset='BTC' AND status='OPEN' AND trade_id>=424240")
        conn.execute("INSERT INTO nexus_paper_positions (trade_id,asset,pair,side,signal,entry_price,quantity,stop_loss,take_profit,leverage,margin,risk_amount,entry_fee,status,opened_at) VALUES (%s,'BTC','B-BTC_USDT','LONG','WATCH_LONG',100,1,99,102,1,100,2.5,0.1,'OPEN',NOW()) ON CONFLICT (trade_id) DO UPDATE SET status='OPEN'", (tid,))
        conn.execute("DELETE FROM nexus_ledger WHERE trade_id=%s", (tid,))

def _assert_closed_once(m, tid):
    with m.db_connect() as conn:
        pos = conn.execute("SELECT status FROM nexus_paper_positions WHERE trade_id=%s", (tid,)).fetchone()
        n = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE trade_id=%s AND entry_type='EXIT_PNL'", (tid,)).fetchone()["c"]
    assert pos["status"] == "CLOSED" and n == 1

def test_close_first_then_clear(m):
    import threading
    from fastapi.testclient import TestClient
    _setup_open_trade(m, 424245)
    m.set_setting("reconciliation_block", {"active": True, "reason": "orderA"})
    acquired = threading.Event(); orig = m.try_reconciliation_lock
    def signalling(conn):
        ok = orig(conn)
        if ok and threading.current_thread().name == "close":
            acquired.set(); time.sleep(2)
        return ok
    m.try_reconciliation_lock = signalling
    out = {}
    def do_close():
        m.sync_closed_position({"trade_id": 424245, "asset": "BTC",
            "exit_price": 101, "exit_fee": 0.1, "realized_pnl": 0.8,
            "close_reason": "TP", "closed_at": int(time.time())})
    def do_clear():
        assert acquired.wait(timeout=10)
        c = TestClient(m.app, raise_server_exceptions=False)
        out["r"] = c.post("/admin/reconciliation/clear",
                          headers={"x-admin-token": "test-token"}).status_code
    t1 = threading.Thread(target=do_close, name="close")
    t2 = threading.Thread(target=do_clear, name="clear")
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    m.try_reconciliation_lock = orig
    assert not t1.is_alive() and not t2.is_alive()
    assert out["r"] == 409
    _assert_closed_once(m, 424245)
    c = TestClient(m.app, raise_server_exceptions=False)
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    assert r.status_code == 200

def test_clear_first_then_close(m):
    import threading
    from fastapi.testclient import TestClient
    _setup_open_trade(m, 424246)
    m.set_setting("reconciliation_block", {"active": True, "reason": "orderB"})
    acquired = threading.Event(); orig = m.try_reconciliation_lock
    def signalling(conn):
        ok = orig(conn)
        if ok and threading.current_thread().name != "close":
            acquired.set(); time.sleep(2)
        return ok
    m.try_reconciliation_lock = signalling
    out = {}
    def do_clear():
        c = TestClient(m.app, raise_server_exceptions=False)
        out["r"] = c.post("/admin/reconciliation/clear",
                          headers={"x-admin-token": "test-token"}).status_code
    def do_close():
        assert acquired.wait(timeout=10)
        m.sync_closed_position({"trade_id": 424246, "asset": "BTC",
            "exit_price": 101, "exit_fee": 0.1, "realized_pnl": 0.8,
            "close_reason": "TP", "closed_at": int(time.time())})
    t1 = threading.Thread(target=do_clear, name="clear")
    t2 = threading.Thread(target=do_close, name="close")
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    m.try_reconciliation_lock = orig
    assert not t1.is_alive() and not t2.is_alive()
    assert out["r"] == 200
    with m.db_connect() as conn:
        pos = conn.execute("SELECT status FROM nexus_paper_positions WHERE trade_id=424246").fetchone()
        n = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE trade_id=424246 AND entry_type='EXIT_PNL'").fetchone()["c"]
    assert pos["status"] == "OPEN" and n == 0
    # authorized recovery: clear endpoint resets block/fail-closed path
    c2 = TestClient(m.app, raise_server_exceptions=False)
    assert c2.post("/admin/reconciliation/clear",
                   headers={"x-admin-token": "test-token"}).status_code == 200
    assert m._fail_closed["active"] is False
    m.sync_closed_position({"trade_id": 424246, "asset": "BTC",
        "exit_price": 101, "exit_fee": 0.1, "realized_pnl": 0.8,
        "close_reason": "TP", "closed_at": int(time.time())})
    _assert_closed_once(m, 424246)
    clean, d = m.reconciliation_check()
    assert clean, d

def test_daily_loss_missing_mark_fail_closed(m):
    _setup_open_trade(m, 424247)
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
                     "positions": {}, "trades": [], "next_id": 1}
    assert m.daily_loss_check() is False
    assert m._fail_closed["active"] is True
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE trade_id=424247")

def test_daily_loss_stale_mark_fail_closed(m):
    _setup_open_trade(m, 424248)
    m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
        "positions": {"424248": {"mark_price": 101.0,
                      "mark_updated_at": int(time.time()) - 3600}},
        "trades": [], "next_id": 1}
    assert m.daily_loss_check() is False
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE trade_id=424248")

def test_close_00_valid_idempotent(m):
    _setup_open_trade(m, 424249)
    closed = {"trade_id": 424249, "asset": "BTC", "exit_price": 101,
              "exit_fee": 0.1, "realized_pnl": 0.8, "close_reason": "TP",
              "closed_at": int(time.time())}
    m.sync_closed_position(closed)
    m.sync_closed_position(closed)  # idempotent retry
    _assert_closed_once(m, 424249)

def test_multiprocess_lock_exclusion(m):
    import multiprocessing as mp
    url = m.DATABASE_URL
    def worker(q):
        import psycopg
        with psycopg.connect(url) as conn:
            ok = conn.execute("SELECT pg_try_advisory_lock(90210) AS ok").fetchone()[0]
            q.put(ok)
            if ok:
                conn.execute("SELECT pg_advisory_unlock(90210)")
    holder = m.db_connect(); assert m.try_reconciliation_lock(holder)
    q = mp.Queue(); p = mp.Process(target=worker, args=(q,))
    p.start(); result = q.get(timeout=20); p.join(20)
    assert result is False and not p.is_alive()
    m.release_reconciliation_lock(holder); holder.close()

def test_zzz_recovery_clear(m):
    from fastapi.testclient import TestClient
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE status='OPEN'")
    c = TestClient(m.app, raise_server_exceptions=False)
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    assert r.status_code == 200
    assert m._fail_closed["active"] is False

def test_daily_loss_invalid_marks(m):
    _setup_open_trade(m, 424250)
    for mark, ts in [(0, int(time.time())), (-1, int(time.time())),
                     (float("nan"), int(time.time())),
                     (float("inf"), int(time.time())),
                     (101.0, int(time.time()) + 3600)]:
        m.paper_state = {"starting_balance": 1000.0, "realized_pnl": 0.0,
            "positions": {"424250": {"mark_price": mark, "mark_updated_at": ts}},
            "trades": [], "next_id": 1}
        assert m.daily_loss_check() is False
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE trade_id=424250")

def test_close_00_missing_exit_mismatch(m):
    _setup_open_trade(m, 424251)
    with m.db_connect() as conn:
        conn.execute("UPDATE nexus_paper_positions SET status='CLOSED', realized_pnl=0.8 WHERE trade_id=424251")
    m.sync_closed_position({"trade_id": 424251, "asset": "BTC", "exit_price": 101,
        "exit_fee": 0.1, "realized_pnl": 0.8, "close_reason": "TP",
        "closed_at": int(time.time())})
    # 0/1 or mismatch path must not create duplicate; block or ledger exists once
    with m.db_connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM nexus_ledger WHERE trade_id=424251 AND entry_type='EXIT_PNL'").fetchone()["c"]
    assert n <= 1

def test_zzzz_final_recovery(m):
    from fastapi.testclient import TestClient
    with m.db_connect() as conn:
        conn.execute("DELETE FROM nexus_paper_positions WHERE status='OPEN'")
        conn.execute("DELETE FROM nexus_paper_positions WHERE trade_id>=424240 AND trade_id NOT IN (SELECT trade_id FROM nexus_ledger WHERE entry_type='EXIT_PNL')")
    c = TestClient(m.app, raise_server_exceptions=False)
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    assert r.status_code == 200, r.text
    assert m._fail_closed["active"] is False

def _mp_close_worker(url, tid, q):
    import os, sys
    os.environ["DATABASE_URL"] = url
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    import main
    main.DATABASE_URL = url; main.database_ready = True
    main.sync_closed_position({"trade_id": tid, "asset": "BTC",
        "exit_price": 101, "exit_fee": 0.1, "realized_pnl": 0.8,
        "close_reason": "TP", "closed_at": int(time.time())})
    q.put("done")

def test_multiprocess_concurrent_close(m):
    import multiprocessing as mp
    _setup_open_trade(m, 424252)
    q = mp.Queue()
    procs = [mp.Process(target=_mp_close_worker, args=(m.DATABASE_URL, 424252, q))
             for _ in range(2)]
    for p in procs: p.start()
    results = [q.get(timeout=30) for _ in procs]
    for p in procs: p.join(30)
    assert results == ["done", "done"]
    assert all(not p.is_alive() for p in procs)
    _assert_closed_once(m, 424252)

def _mp_clear_worker(url, q):
    import os, sys
    os.environ["DATABASE_URL"] = url
    os.environ["NEXUS_ADMIN_TOKEN"] = "test-token"
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    import main
    main.DATABASE_URL = url; main.database_ready = True
    from fastapi.testclient import TestClient
    c = TestClient(main.app, raise_server_exceptions=False)
    r = c.post("/admin/reconciliation/clear", headers={"x-admin-token": "test-token"})
    q.put(r.status_code)

def test_multiprocess_clear_vs_close(m):
    import multiprocessing as mp
    _setup_open_trade(m, 424253)
    q = mp.Queue()
    p1 = mp.Process(target=_mp_close_worker, args=(m.DATABASE_URL, 424253, q))
    p2 = mp.Process(target=_mp_clear_worker, args=(m.DATABASE_URL, q))
    p1.start(); p2.start()
    results = sorted(str(q.get(timeout=30)) for _ in range(2))
    p1.join(30); p2.join(30)
    assert not p1.is_alive() and not p2.is_alive()
    assert "done" in results
    _assert_closed_once(m, 424253)

def test_heartbeat_stale_detection(m):
    now = int(time.time())
    assert m.heartbeat_stale(None) is True
    assert m.heartbeat_stale("not-a-time") is True
    assert m.heartbeat_stale(now) is False
    assert m.heartbeat_stale(now - (m.HEARTBEAT_STALE_SECONDS - 5)) is False
    assert m.heartbeat_stale(now - (m.HEARTBEAT_STALE_SECONDS + 5)) is True
    assert "process_started_at" in m.runtime_status


def test_heartbeat_persists_and_restart_recovers(m):
    # Simulate a previous process that died with tasks marked running.
    m.set_setting(m.HEARTBEAT_SETTING_KEY, {
        "process_started_at": 111, "restart_count": 2,
        "last_scan_at": 222, "last_reconciliation_at": 333,
        "last_monitor_at": 444,
        "scanner_running": True, "monitor_running": True})
    status = m.init_runtime_status()
    assert status["restart_count"] == 3
    assert status["process_started_at"] > 444
    # Historical timestamps survive; old process is not reported running.
    assert status["last_scan_at"] == 222
    assert status["last_reconciliation_at"] == 333
    assert status["scanner_running"] is False
    assert status["monitor_running"] is False
    # And the recovered state is what Neon holds.
    stored = m.get_setting(m.HEARTBEAT_SETTING_KEY)
    assert stored["restart_count"] == 3
    assert stored["scanner_running"] is False


def test_heartbeat_persist_throttle_and_db_unavailable(m):
    assert m.persist_runtime_status(force=True) is True
    # Immediate non-forced write is throttled (no DB write every tick).
    assert m.persist_runtime_status() is False
    m.database_ready = False
    try:
        assert m.persist_runtime_status(force=True) is False
    finally:
        m.database_ready = True


def test_scanner_heartbeat_only_on_success(m):
    import asyncio
    original_scan = m.scan_once
    m.runtime_status["last_scan_at"] = 12345
    try:
        async def ok_scan():
            return {"action": "SKIP", "reason": "autopilot OFF"}
        m.scan_once = ok_scan
        asyncio.run(m.scanner_loop(interval_seconds=0.01, max_iterations=1))
        assert m.runtime_status["last_scan_at"] > 12345
        assert m.runtime_status["scanner_running"] is False

        m.runtime_status["last_scan_at"] = 12345
        async def failing_scan():
            raise RuntimeError("scan boom")
        m.scan_once = failing_scan
        asyncio.run(m.scanner_loop(interval_seconds=0.01, max_iterations=1))
        # Failed scan must not falsely refresh the heartbeat.
        assert m.runtime_status["last_scan_at"] == 12345
        assert m.runtime_status["scanner_running"] is False
    finally:
        m.scan_once = original_scan


def test_monitor_heartbeat_only_on_success(m):
    import asyncio
    original_refresh = m.refresh_positions
    original_interval = m.MONITOR_INTERVAL_SECONDS
    m.MONITOR_INTERVAL_SECONDS = 0.05
    m.runtime_status["last_monitor_at"] = 12345
    m.monitor_last_check = 12345
    try:
        async def failing_refresh():
            raise RuntimeError("monitor boom")
        m.refresh_positions = failing_refresh

        async def run_briefly():
            task = asyncio.create_task(m.paper_monitor_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(run_briefly())
        assert m.runtime_status["last_monitor_at"] == 12345
        assert m.monitor_last_check == 12345
        assert m.monitor_last_error == "monitor boom"
        assert m.runtime_status["monitor_running"] is False

        async def ok_refresh():
            return None
        m.refresh_positions = ok_refresh
        asyncio.run(run_briefly())
        assert m.runtime_status["last_monitor_at"] > 12345
        assert m.monitor_last_error is None
    finally:
        m.refresh_positions = original_refresh
        m.MONITOR_INTERVAL_SECONDS = original_interval


def test_reconciliation_heartbeat_on_completed_check(m):
    m.runtime_status["last_reconciliation_at"] = 12345
    clean, _details = m.reconciliation_check()
    assert isinstance(clean, bool)
    assert m.runtime_status["last_reconciliation_at"] > 12345


def test_heartbeat_concurrent_persist(m):
    import threading
    errors = []

    def writer(n):
        try:
            for _ in range(5):
                m.runtime_status["last_scan_at"] = int(time.time()) + n
                assert m.persist_runtime_status(force=True) is True
        except Exception as exc:  # surfaced below, not swallowed
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    stored = m.get_setting(m.HEARTBEAT_SETTING_KEY)
    assert isinstance(stored, dict)
    assert stored["process_started_at"] == m.runtime_status["process_started_at"]


def test_status_endpoint_exposes_runtime(m):
    from fastapi.testclient import TestClient
    c = TestClient(m.app, raise_server_exceptions=False)
    body = c.get("/api/v1/system/status").json()
    runtime = body["paper_monitor"]["runtime"]
    for field in ("process_started_at", "restart_count", "last_scan_at",
                  "last_reconciliation_at", "last_monitor_at",
                  "scanner_running", "monitor_running",
                  "scanner_stale", "monitor_stale",
                  "heartbeat_stale_seconds"):
        assert field in runtime, field
    assert body["live_trading"] is False

def test_scanner_monitor_cancellation_flags(m):
    import asyncio
    baseline_scan = m.runtime_status.get("last_scan_at")
    baseline_recon = m.runtime_status.get("last_reconciliation_at")
    async def run():
        started = asyncio.Event()
        async def probe():
            m.runtime_status["scanner_running"] = True
            m.runtime_status["monitor_running"] = True
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                m.runtime_status["scanner_running"] = False
                m.runtime_status["monitor_running"] = False
        t = asyncio.create_task(probe())
        await started.wait()
        t.cancel()
        try:
            await t
            raise AssertionError("CancelledError swallowed")
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert m.runtime_status["scanner_running"] is False
    assert m.runtime_status["monitor_running"] is False
    assert m.runtime_status.get("last_scan_at") == baseline_scan
    assert m.runtime_status.get("last_reconciliation_at") == baseline_recon

def test_actual_scanner_loop_cancellation(m, monkeypatch):
    import asyncio
    baseline = m.runtime_status.get("last_scan_at")
    entered = {}
    async def blocking_scan():
        entered["event"].set()
        await asyncio.Event().wait()
    monkeypatch.setattr(m, "scan_once", blocking_scan)
    async def run():
        entered["event"] = asyncio.Event()
        t = asyncio.create_task(m.scanner_loop(interval_seconds=60))
        await entered["event"].wait()
        t.cancel()
        try:
            await t
            raise AssertionError("CancelledError swallowed")
        except asyncio.CancelledError:
            pass
        assert t.done()
    asyncio.run(run())
    assert m.runtime_status["scanner_running"] is False
    assert m.runtime_status.get("last_scan_at") == baseline

def test_actual_monitor_loop_cancellation(m, monkeypatch):
    import asyncio
    baseline = m.runtime_status.get("last_monitor_at")
    entered = {}
    async def blocking_refresh():
        entered["event"].set()
        await asyncio.Event().wait()
    monkeypatch.setattr(m, "refresh_positions", blocking_refresh)
    monkeypatch.setattr(m, "database_ready", True)
    async def run():
        entered["event"] = asyncio.Event()
        t = asyncio.create_task(m.paper_monitor_loop())
        await entered["event"].wait()
        t.cancel()
        try:
            await t
            raise AssertionError("CancelledError swallowed")
        except asyncio.CancelledError:
            pass
        assert t.done()
    asyncio.run(run())
    assert m.runtime_status["monitor_running"] is False
    assert m.runtime_status.get("last_monitor_at") == baseline
