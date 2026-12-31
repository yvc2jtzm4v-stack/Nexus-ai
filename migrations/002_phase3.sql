-- Phase 3 additive migration. Idempotent. No destructive changes.
CREATE TABLE IF NOT EXISTS nexus_auth_audit (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    endpoint TEXT NOT NULL,
    result TEXT NOT NULL,
    client_ip_hash TEXT
);
ALTER TABLE nexus_paper_positions ADD COLUMN IF NOT EXISTS entry_key TEXT;
ALTER TABLE nexus_paper_positions ADD COLUMN IF NOT EXISTS entry_candle_time TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS nexus_positions_entry_key_unique
    ON nexus_paper_positions(entry_key) WHERE entry_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS nexus_ledger_exit_pnl_unique
    ON nexus_ledger(trade_id) WHERE entry_type='EXIT_PNL';
CREATE SEQUENCE IF NOT EXISTS nexus_trade_id_seq;
SELECT setval('nexus_trade_id_seq',
  GREATEST(COALESCE((SELECT MAX(trade_id) FROM nexus_paper_positions),0),1), true);
