-- Migration 001: Add outbound kind field to support cold outbound
-- Safe to run multiple times (idempotent)

BEGIN;

ALTER TABLE outbound_queue
    ADD COLUMN IF NOT EXISTS kind VARCHAR(32) NOT NULL DEFAULT 'INBOUND_REPLY';

ALTER TABLE outbound_queue
    ADD COLUMN IF NOT EXISTS recipient_email VARCHAR(320);

ALTER TABLE outbound_queue
    ADD COLUMN IF NOT EXISTS subject TEXT;

ALTER TABLE outbound_queue
    ADD COLUMN IF NOT EXISTS prospect_metadata JSONB;

CREATE INDEX IF NOT EXISTS idx_outbound_kind_status
    ON outbound_queue(kind, status);

UPDATE outbound_queue
   SET kind = 'INBOUND_REPLY'
 WHERE kind IS NULL;

ALTER TABLE outbound_queue
    ALTER COLUMN inbound_id DROP NOT NULL;

COMMIT;
