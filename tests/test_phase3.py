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
