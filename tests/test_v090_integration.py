"""v0.9.0 integration tests: real PostgreSQL (pgserver), migration, auth.

No trades are placed. Autopilot stays OFF except explicit toggle tests
against the throwaway test database.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

LIVE_STATE = {
    "starting_balance": 1000.0,
    "realized_pnl": -3.272368,
    "positions": {},
    "trades": [{
        "trade_id": 1, "asset": "BTC", "pair": "B-BTC_USDT", "side": "LONG",
        "signal": "WATCH_LONG", "entry_price": 47296.4, "quantity": 0.01472654,
        "stop_loss": 47126.6384870882, "take_profit": 47635.9230258236,
        "leverage": 1, "margin": 696.512326, "risk_amount": 2.5,
        "entry_fee": 0.348256, "exit_price": 47121.4, "exit_fee": 0.346968,
        "realized_pnl": -3.272368, "status": "CLOSED",
        "close_reason": "STOP_LOSS", "opened_at": 1797668123,
        "closed_at": 1797669549,
        "strategy_reason": "15m trend and 5m EMA/RSI confirmation.",
    }],
    "next_id": 2,
}


@pytest.fixture(scope="module")
def db_url(tmp_path_factory):
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg")))
    url = server.get_uri()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE nexus_paper_state (
                id INTEGER PRIMARY KEY, state JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.execute("INSERT INTO nexus_paper_state (id, state) VALUES (1, %s)",
                     (json.dumps(LIVE_STATE),))
    os.environ["DATABASE_URL"] = url
    os.environ["NEXUS_ADMIN_TOKEN"] = "test-token-not-a-secret"
    yield url
    server.cleanup()


def run_sql_file(url, name):
    path = os.path.join(os.path.dirname(__file__), "..", "migrations", name)
    script = open(path).read()
    lines = [ln for ln in script.splitlines()
             if ln.strip().upper() not in ("BEGIN;", "COMMIT;")]
    with psycopg.connect(url) as conn:
        with conn.transaction():
            conn.execute("\n".join(lines))


def scalar(url, sql):
    with psycopg.connect(url) as conn:
        return conn.execute(sql).fetchone()[0]


def test_migration_twice_preserves_account(db_url):
    run_sql_file(db_url, "001_v090_paper_autopilot.sql")
    run_sql_file(db_url, "001_v090_paper_autopilot.sql")  # idempotent
    assert float(scalar(db_url, "SELECT SUM(amount) FROM nexus_ledger")) == \
        pytest.approx(996.727632)
    assert scalar(db_url, "SELECT COUNT(*) FROM nexus_ledger") == 2
    assert scalar(db_url, "SELECT COUNT(*) FROM nexus_paper_positions "
                           "WHERE status='CLOSED'") == 1
    assert scalar(db_url, "SELECT COUNT(*) FROM nexus_paper_positions "
                           "WHERE status='OPEN'") == 0
    assert scalar(db_url, "SELECT value FROM nexus_settings "
                           "WHERE key='autopilot_enabled'") is False
    assert scalar(db_url, "SELECT COUNT(*) FROM nexus_schema_migrations") == 1
    assert scalar(db_url, "SELECT COUNT(*) FROM "
                           "nexus_paper_state_backup_v080") == 1


def test_partial_failure_rolls_back_then_retry(db_url):
    with pytest.raises(Exception):
        with psycopg.connect(db_url) as conn:
            with conn.transaction():
                conn.execute("INSERT INTO nexus_settings (key, value) "
                             "VALUES ('partial_test', '1'::jsonb)")
                conn.execute("SELECT * FROM table_that_does_not_exist")
    assert scalar(db_url, "SELECT COUNT(*) FROM nexus_settings "
                           "WHERE key='partial_test'") == 0
    run_sql_file(db_url, "001_v090_paper_autopilot.sql")  # retry succeeds
    assert float(scalar(db_url, "SELECT SUM(amount) FROM nexus_ledger")) == \
        pytest.approx(996.727632)


def test_rollback_sync_back_preserves_data(db_url):
    run_sql_file(db_url, "rollback_sync_back_to_v080.sql")
    with psycopg.connect(db_url) as conn:
        state = conn.execute("SELECT state FROM nexus_paper_state "
                             "WHERE id=1").fetchone()[0]
    assert state["starting_balance"] == pytest.approx(1000.0)
    assert state["realized_pnl"] == pytest.approx(-3.272368)
    assert len(state["trades"]) == 1
    assert state["next_id"] == 2


def test_auth_and_compatibility(db_url):
    from fastapi.testclient import TestClient
    import main
    main.DATABASE_URL = db_url
    main.init_database()
    main.run_v090_migration()
    main.paper_state = main.load_state()
    client = TestClient(main.app, raise_server_exceptions=False)

    # GET endpoints readable.
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/system/status").json()["live_trading"] is False
    assert client.get("/status").status_code == 200
    assert client.get("/balance").status_code == 200

    # POST without / with wrong token rejected; no trade placed.
    assert client.post("/api/v1/paper/open", json={}).status_code == 401
    assert client.post("/api/v1/paper/open", json={},
                       headers={"x-admin-token": "wrong"}).status_code == 401
    assert client.post("/api/v1/paper/close",
                       json={"trade_id": 1}).status_code == 401
    assert client.post("/autopilot/on").status_code == 401

    # Correct token permitted (toggle only, then back OFF; no trades).
    headers = {"x-admin-token": "test-token-not-a-secret"}
    r = client.post("/autopilot/on", headers=headers)
    assert r.status_code == 200 and r.json()["autopilot"] is True
    assert "test-token" not in r.text
    r = client.post("/autopilot/off", headers=headers)
    assert r.status_code == 200 and r.json()["autopilot"] is False

    # Missing token configuration fails safely.
    saved = os.environ.pop("NEXUS_ADMIN_TOKEN")
    try:
        assert client.post("/autopilot/on", headers=headers).status_code == 503
    finally:
        os.environ["NEXUS_ADMIN_TOKEN"] = saved
