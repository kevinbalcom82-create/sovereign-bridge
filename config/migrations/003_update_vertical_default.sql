-- Update vertical_shield default for Suncoast Treasures
-- Original default 'FHA' was from a prior project's schema reuse.
ALTER TABLE compliance_audit_log
    ALTER COLUMN vertical_shield SET DEFAULT 'RETAIL';

-- Backfill any existing rows (none yet, but defensive)
UPDATE compliance_audit_log SET vertical_shield = 'RETAIL' WHERE vertical_shield = 'FHA';
