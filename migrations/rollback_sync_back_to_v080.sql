-- NEXUS AI v0.9.0 rollback / recovery procedure
--
-- IMPORTANT: redeploying v0.8.0 alone does NOT restore the latest account
-- state, because v0.9.0 trades live in the new tables, not in the old JSONB
-- blob. Run this sync-back FIRST, verify the reconciliation queries at the
-- bottom, and only then redeploy v0.8.0.
--
-- This script rebuilds the v0.8.0 JSONB state from the v0.9.0 tables so all
-- trades and balance changes created after migration are preserved.
-- It does not drop any v0.9.0 table; they remain for audit/recovery.

BEGIN;

-- Safety copy of whatever JSONB state exists right now.
INSERT INTO nexus_paper_state_backup_v080 (id, state)
SELECT id, state FROM nexus_paper_state WHERE id = 1
ON CONFLICT (id) DO UPDATE
    SET state = EXCLUDED.state, backed_up_at = NOW();

WITH rebuilt AS (
    SELECT jsonb_build_object(
        'starting_balance', COALESCE((
            SELECT amount FROM nexus_ledger
            WHERE entry_type = 'STARTING_BALANCE'), 1000.0),
        'realized_pnl', COALESCE((
            SELECT SUM(amount) FROM nexus_ledger
            WHERE entry_type IN ('MIGRATION_REALIZED_PNL', 'EXIT_PNL',
                                 'ENTRY_FEE', 'MANUAL_ADJUSTMENT')), 0),
        'positions', COALESCE((
            SELECT jsonb_object_agg(trade_id::text,
                       (to_jsonb(p) - 'status' - 'closed_at' - 'exit_price'
                        - 'exit_fee' - 'realized_pnl' - 'close_reason')
                       || jsonb_build_object(
                            'opened_at', EXTRACT(EPOCH FROM opened_at)::bigint,
                            'mark_price', entry_price,
                            'unrealized_pnl', 0))
            FROM nexus_paper_positions p WHERE status = 'OPEN'), '{}'::jsonb),
        'trades', COALESCE((
            SELECT jsonb_agg(
                       to_jsonb(p) || jsonb_build_object(
                            'opened_at', EXTRACT(EPOCH FROM opened_at)::bigint,
                            'closed_at', EXTRACT(EPOCH FROM closed_at)::bigint,
                            'mark_price', exit_price,
                            'unrealized_pnl', realized_pnl)
                       ORDER BY closed_at DESC)
            FROM nexus_paper_positions p WHERE status = 'CLOSED'), '[]'::jsonb),
        'next_id', COALESCE((SELECT MAX(trade_id) + 1
                             FROM nexus_paper_positions), 1)
    ) AS state
)
INSERT INTO nexus_paper_state (id, state, updated_at)
SELECT 1, state, NOW() FROM rebuilt
ON CONFLICT (id) DO UPDATE
    SET state = EXCLUDED.state, updated_at = NOW();

COMMIT;

-- Reconciliation checks (run after sync-back, before redeploying v0.8.0):
-- 1. Ledger balance must equal starting balance + realised P&L:
--    SELECT SUM(amount) FROM nexus_ledger;
-- 2. Closed-trade P&L in positions must match ledger EXIT_PNL + migration row:
--    SELECT SUM(realized_pnl) FROM nexus_paper_positions WHERE status='CLOSED';
-- 3. Open positions per asset must be 0 or 1:
--    SELECT asset, COUNT(*) FROM nexus_paper_positions
--    WHERE status='OPEN' GROUP BY asset;
