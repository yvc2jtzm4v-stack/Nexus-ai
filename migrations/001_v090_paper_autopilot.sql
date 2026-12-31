-- NEXUS AI v0.9.0 database migration 001
-- Paper trading only. Live trading stays OFF. No exchange credentials.
-- Idempotent and transactional: safe to run more than once.
-- Existing v0.8.0 JSONB state is backed up first and never reset.

BEGIN;

-- 1. Migration version marker -------------------------------------------
CREATE TABLE IF NOT EXISTS nexus_schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Backup of the v0.8.0 state before any change ------------------------
CREATE TABLE IF NOT EXISTS nexus_paper_state_backup_v080 (
    id          INTEGER PRIMARY KEY,
    state       JSONB NOT NULL,
    backed_up_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO nexus_paper_state_backup_v080 (id, state)
SELECT id, state FROM nexus_paper_state WHERE id = 1
ON CONFLICT (id) DO NOTHING;

-- 3. Settings ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS nexus_settings (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO nexus_settings (key, value) VALUES
    ('autopilot_enabled',      'false'::jsonb),
    ('live_trading_enabled',   'false'::jsonb),
    ('risk_percent',           '0.25'::jsonb),
    ('leverage',               '1'::jsonb),
    ('scan_interval_seconds',  '60'::jsonb),
    ('confirmations_required', '2'::jsonb),
    ('daily_loss_limit_pct',   '3'::jsonb),
    ('daily_loss_timezone',    '"Asia/Kolkata"'::jsonb),
    ('kill_switch',            '{"active": false, "reason": null, "since": null}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- 4. Confirmation state ---------------------------------------------------
CREATE TABLE IF NOT EXISTS nexus_confirmation_state (
    asset            TEXT PRIMARY KEY CHECK (asset IN ('BTC', 'ETH')),
    signal           TEXT NOT NULL DEFAULT 'NO_TRADE',
    confirmations    INTEGER NOT NULL DEFAULT 0 CHECK (confirmations >= 0),
    last_candle_time BIGINT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO nexus_confirmation_state (asset) VALUES ('BTC'), ('ETH')
ON CONFLICT (asset) DO NOTHING;

-- 5. Paper positions (open and closed) ------------------------------------
CREATE TABLE IF NOT EXISTS nexus_paper_positions (
    trade_id      BIGINT PRIMARY KEY,
    asset         TEXT NOT NULL CHECK (asset IN ('BTC', 'ETH')),
    pair          TEXT NOT NULL,
    side          TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    signal        TEXT,
    entry_price   NUMERIC NOT NULL CHECK (entry_price > 0),
    quantity      NUMERIC NOT NULL CHECK (quantity > 0),
    stop_loss     NUMERIC NOT NULL CHECK (stop_loss > 0),
    take_profit   NUMERIC NOT NULL CHECK (take_profit > 0),
    leverage      INTEGER NOT NULL DEFAULT 1 CHECK (leverage = 1),
    margin        NUMERIC NOT NULL DEFAULT 0,
    risk_amount   NUMERIC NOT NULL DEFAULT 0,
    entry_fee     NUMERIC NOT NULL DEFAULT 0,
    exit_price    NUMERIC,
    exit_fee      NUMERIC,
    realized_pnl  NUMERIC,
    status        TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
    close_reason  TEXT,
    strategy_reason TEXT,
    opened_at     TIMESTAMPTZ NOT NULL,
    closed_at     TIMESTAMPTZ
);

-- At most one OPEN position per asset, enforced by the database itself.
CREATE UNIQUE INDEX IF NOT EXISTS nexus_one_open_position_per_asset
    ON nexus_paper_positions (asset) WHERE status = 'OPEN';

-- 6. Ledger ----------------------------------------------------------------
-- Every balance change is one row. Historical realised P&L from v0.8.0 is
-- already net of entry+exit fees, so fees are never recorded a second time.
CREATE TABLE IF NOT EXISTS nexus_ledger (
    id            BIGSERIAL PRIMARY KEY,
    trade_id      BIGINT REFERENCES nexus_paper_positions(trade_id),
    entry_type    TEXT NOT NULL CHECK (entry_type IN (
                      'STARTING_BALANCE', 'MIGRATION_REALIZED_PNL',
                      'ENTRY_FEE', 'EXIT_PNL', 'MANUAL_ADJUSTMENT')),
    amount        NUMERIC NOT NULL,
    balance_after NUMERIC NOT NULL,
    note          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One starting-balance row and one migration-adjustment row, ever.
CREATE UNIQUE INDEX IF NOT EXISTS nexus_ledger_singleton_entries
    ON nexus_ledger (entry_type)
    WHERE entry_type IN ('STARTING_BALANCE', 'MIGRATION_REALIZED_PNL');

-- 7. Scan logs --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS nexus_scan_logs (
    id            BIGSERIAL PRIMARY KEY,
    scanned_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    asset         TEXT NOT NULL,
    price         NUMERIC,
    signal        TEXT,
    confirmations INTEGER,
    action        TEXT NOT NULL,
    reason        TEXT
);

-- 8. Daily loss state (IST day boundary, timestamps stored in UTC) ----------
CREATE TABLE IF NOT EXISTS nexus_daily_state (
    day            DATE PRIMARY KEY,
    start_equity   NUMERIC NOT NULL,
    kill_switch    BOOLEAN NOT NULL DEFAULT FALSE,
    kill_reason    TEXT,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. Migrate existing v0.8.0 positions and trades ---------------------------
-- Duplicate trade IDs are skipped safely; nothing is overwritten.
INSERT INTO nexus_paper_positions (
    trade_id, asset, pair, side, signal, entry_price, quantity, stop_loss,
    take_profit, leverage, margin, risk_amount, entry_fee, status,
    strategy_reason, opened_at)
SELECT
    (p.value->>'trade_id')::bigint, p.value->>'asset', p.value->>'pair',
    p.value->>'side', p.value->>'signal',
    (p.value->>'entry_price')::numeric, (p.value->>'quantity')::numeric,
    (p.value->>'stop_loss')::numeric, (p.value->>'take_profit')::numeric,
    COALESCE((p.value->>'leverage')::int, 1),
    COALESCE((p.value->>'margin')::numeric, 0),
    COALESCE((p.value->>'risk_amount')::numeric, 0),
    COALESCE((p.value->>'entry_fee')::numeric, 0),
    'OPEN', p.value->>'strategy_reason',
    CASE WHEN p.value->>'opened_at' ~ '^[0-9]+$' THEN to_timestamp((p.value->>'opened_at')::bigint) ELSE (p.value->>'opened_at')::timestamptz END
FROM nexus_paper_state s, jsonb_each(s.state->'positions') AS p
WHERE s.id = 1
ON CONFLICT (trade_id) DO NOTHING;

INSERT INTO nexus_paper_positions (
    trade_id, asset, pair, side, signal, entry_price, quantity, stop_loss,
    take_profit, leverage, margin, risk_amount, entry_fee, exit_price,
    exit_fee, realized_pnl, status, close_reason, strategy_reason,
    opened_at, closed_at)
SELECT
    (t->>'trade_id')::bigint, t->>'asset', t->>'pair', t->>'side',
    t->>'signal', (t->>'entry_price')::numeric, (t->>'quantity')::numeric,
    (t->>'stop_loss')::numeric, (t->>'take_profit')::numeric,
    COALESCE((t->>'leverage')::int, 1),
    COALESCE((t->>'margin')::numeric, 0),
    COALESCE((t->>'risk_amount')::numeric, 0),
    COALESCE((t->>'entry_fee')::numeric, 0),
    (t->>'exit_price')::numeric, (t->>'exit_fee')::numeric,
    (t->>'realized_pnl')::numeric, 'CLOSED', t->>'close_reason',
    t->>'strategy_reason',
    CASE WHEN t->>'opened_at' ~ '^[0-9]+$' THEN to_timestamp((t->>'opened_at')::bigint) ELSE (t->>'opened_at')::timestamptz END,
    CASE WHEN t->>'closed_at' ~ '^[0-9]+$' THEN to_timestamp((t->>'closed_at')::bigint) ELSE (t->>'closed_at')::timestamptz END
FROM nexus_paper_state s, jsonb_array_elements(s.state->'trades') AS t
WHERE s.id = 1
ON CONFLICT (trade_id) DO NOTHING;

-- 10. Ledger opening entries: starting balance and historical realised P&L
--     recorded separately, exactly once.
INSERT INTO nexus_ledger (entry_type, amount, balance_after, note)
SELECT 'STARTING_BALANCE',
       (s.state->>'starting_balance')::numeric,
       (s.state->>'starting_balance')::numeric,
       'Original v0.8.0 starting balance (USDT, unchanged)'
FROM nexus_paper_state s WHERE s.id = 1
ON CONFLICT (entry_type) WHERE entry_type IN ('STARTING_BALANCE', 'MIGRATION_REALIZED_PNL')
DO NOTHING;

INSERT INTO nexus_ledger (entry_type, amount, balance_after, note)
SELECT 'MIGRATION_REALIZED_PNL',
       (s.state->>'realized_pnl')::numeric,
       (s.state->>'starting_balance')::numeric + (s.state->>'realized_pnl')::numeric,
       'Historical v0.8.0 realised P&L, already net of fees'
FROM nexus_paper_state s WHERE s.id = 1
ON CONFLICT (entry_type) WHERE entry_type IN ('STARTING_BALANCE', 'MIGRATION_REALIZED_PNL')
DO NOTHING;

-- 11. Version marker ---------------------------------------------------------
INSERT INTO nexus_schema_migrations (version) VALUES ('001_v090_paper_autopilot')
ON CONFLICT (version) DO NOTHING;

COMMIT;
