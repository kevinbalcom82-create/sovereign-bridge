-- Sovereign Factory Core Schema

-- 1. System State (The Factory Settings)
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. Inbound Queue (Incoming Data/Leads)
CREATE TABLE IF NOT EXISTS inbound_queue (
    id SERIAL PRIMARY KEY,
    source_platform TEXT,
    raw_payload JSONB,
    status TEXT DEFAULT 'PENDING', -- PENDING, PROCESSING, ARCHIVED
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 3. Outbound Queue (AI Drafted Responses)
CREATE TABLE IF NOT EXISTS outbound_queue (
    id SERIAL PRIMARY KEY,
    recipient_id TEXT,
    draft_content TEXT,
    agent_id TEXT,
    status TEXT DEFAULT 'DRAFT', -- DRAFT, SHIELD_REVIEW, SENT
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 4. Compliance Audit Log (The Black Box)
CREATE TABLE IF NOT EXISTS compliance_audit_log (
    uaid TEXT PRIMARY KEY, -- Universal AI ID for tracking
    client_id TEXT,
    action_taken TEXT,
    message_content TEXT,
    direction TEXT, -- INBOUND or OUTBOUND
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Initial System Seeds
INSERT INTO system_state (key, value) VALUES 
('SOVEREIGN_MODE', 'STANDARD'),
('CURRENT_SHIFT', 'DAY'),
('PIXEL_STATUS', 'ACTIVE');
