-- 1. Align Inbound Queue with Claude Review
ALTER TABLE inbound_queue RENAME COLUMN source_platform TO source;
ALTER TABLE inbound_queue ADD COLUMN IF NOT EXISTS sender_email TEXT;
ALTER TABLE inbound_queue ADD COLUMN IF NOT EXISTS sender_name TEXT;
ALTER TABLE inbound_queue ADD COLUMN IF NOT EXISTS vertical TEXT;
ALTER TABLE inbound_queue ADD COLUMN IF NOT EXISTS processed_at TIMESTAMP;

-- 2. Align Audit Log (Adding Missing NOT NULL Columns)
ALTER TABLE compliance_audit_log ADD COLUMN IF NOT EXISTS vertical_shield TEXT DEFAULT 'FHA';
ALTER TABLE compliance_audit_log ADD COLUMN IF NOT EXISTS sender_role TEXT DEFAULT 'SYSTEM';
ALTER TABLE compliance_audit_log ADD COLUMN IF NOT EXISTS recipient_identifier TEXT DEFAULT 'UNKNOWN';

-- 3. Create Suppression Table (For Deduplication)
CREATE TABLE IF NOT EXISTS suppression_list (
    id SERIAL PRIMARY KEY,
    entity_type TEXT CHECK (entity_type IN ('EMAIL', 'DOMAIN')),
    contact_value TEXT UNIQUE NOT NULL,
    reason TEXT,
    expires_at TIMESTAMP
);
