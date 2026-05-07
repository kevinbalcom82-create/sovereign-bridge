-- 004_bridge_columns.sql
-- Bridge integration columns: dedup + draft linkage
-- Safe to run multiple times (uses IF NOT EXISTS guards)

-- 1. Track Microsoft Graph message IDs to prevent duplicate processing.
--    If the bridge crashes between "save to DB" and "mark as read",
--    the next poll cycle would otherwise re-process the same email.
--    UNIQUE constraint enforces idempotency at the DB layer.
ALTER TABLE inbound_queue
    ADD COLUMN IF NOT EXISTS graph_message_id TEXT;

-- Add UNIQUE constraint separately so IF NOT EXISTS works on the column.
-- This pattern: try to add, swallow error if it already exists.
DO 
$$
BEGIN
    ALTER TABLE inbound_queue
        ADD CONSTRAINT inbound_queue_graph_message_id_key UNIQUE (graph_message_id);
EXCEPTION
    WHEN duplicate_object THEN NULL;
    WHEN duplicate_table THEN NULL;
END
$$
;

-- 2. Link outbound drafts back to their inbound trigger.
--    Without this, you can't tell which incoming email caused which draft.
ALTER TABLE outbound_queue
    ADD COLUMN IF NOT EXISTS inbound_id INTEGER;

-- FK constraint added separately (same idempotency pattern).
DO 
$$
BEGIN
    ALTER TABLE outbound_queue
        ADD CONSTRAINT outbound_queue_inbound_id_fkey
        FOREIGN KEY (inbound_id) REFERENCES inbound_queue(id) ON DELETE SET NULL;
EXCEPTION
    WHEN duplicate_object THEN NULL;
END
$$
;

-- 3. Index for fast lookups when polling: "have I seen this Graph ID before?"
CREATE INDEX IF NOT EXISTS idx_inbound_graph_id
    ON inbound_queue(graph_message_id);

-- 4. Index for status-based queries (bridge will scan PENDING rows often).
CREATE INDEX IF NOT EXISTS idx_inbound_status
    ON inbound_queue(status);

-- 5. Verification: print the new shape so we can confirm
\echo 'Migration 004 complete. Verifying new columns:'
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name IN ('inbound_queue', 'outbound_queue')
  AND column_name IN ('graph_message_id', 'inbound_id')
ORDER BY table_name, column_name;
