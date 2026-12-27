CREATE TABLE channel_bindings (
    id VARCHAR2(26) PRIMARY KEY,
    account VARCHAR2(80) NOT NULL,
    channel VARCHAR2(20) NOT NULL,
    chat_id VARCHAR2(800) NOT NULL,
    chat_title VARCHAR2(1000) DEFAULT ' ' NOT NULL,
    role VARCHAR2(10) DEFAULT 'reader' NOT NULL CHECK (role IN ('reader','writer')),
    language VARCHAR2(10) DEFAULT 'en' NOT NULL CHECK (language IN ('en','zh-Hant')),
    selected_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
    last_activity TIMESTAMP WITH TIME ZONE,
    deliverable NUMBER(1) DEFAULT 1 NOT NULL CHECK (deliverable IN (0,1)),
    thread_id VARCHAR2(26) REFERENCES threads(id) ON DELETE SET NULL,
    model_profile VARCHAR2(200),
    revoked_at TIMESTAMP WITH TIME ZONE,
    active_job VARCHAR2(26),
    CONSTRAINT channel_binding_chat UNIQUE (account,chat_id)
)
-- statement
CREATE TABLE channel_pairings (
    code_hash VARCHAR2(64) PRIMARY KEY,
    account VARCHAR2(80) NOT NULL,
    role VARCHAR2(10) NOT NULL CHECK (role IN ('reader','writer')),
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    used_at TIMESTAMP WITH TIME ZONE
)
-- statement
CREATE TABLE channel_inbox (
    id VARCHAR2(26) PRIMARY KEY,
    binding_id VARCHAR2(26) NOT NULL REFERENCES channel_bindings(id),
    account VARCHAR2(80) NOT NULL,
    chat_id VARCHAR2(800) NOT NULL,
    event_id VARCHAR2(800) NOT NULL,
    event JSON NOT NULL,
    response JSON DEFAULT JSON('{}') NOT NULL,
    job_id VARCHAR2(26),
    state VARCHAR2(12) DEFAULT 'queued' NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
    CONSTRAINT channel_inbound_identity UNIQUE (account,chat_id,event_id)
)
-- statement
CREATE INDEX channel_inbox_binding ON channel_inbox(binding_id,state,id)
-- statement
CREATE TABLE channel_deliveries (
    id VARCHAR2(26) PRIMARY KEY,
    delivery_key VARCHAR2(200) NOT NULL UNIQUE,
    binding_id VARCHAR2(26) NOT NULL REFERENCES channel_bindings(id),
    kind VARCHAR2(20) NOT NULL,
    body CLOB NOT NULL,
    provenance VARCHAR2(10) DEFAULT 'derived' NOT NULL CHECK (provenance='derived'),
    context JSON DEFAULT JSON('{}') NOT NULL,
    state VARCHAR2(12) DEFAULT 'pending' NOT NULL,
    remote_id VARCHAR2(200),
    attempts NUMBER DEFAULT 0 NOT NULL,
    last_error VARCHAR2(200),
    retry_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
    delivered_at TIMESTAMP WITH TIME ZONE
)
-- statement
CREATE INDEX channel_delivery_binding ON channel_deliveries(binding_id,created_at)

-- statement
CREATE TABLE channel_notifications (
    id VARCHAR2(26) PRIMARY KEY,
    kind VARCHAR2(20) NOT NULL,
    payload JSON NOT NULL,
    provenance VARCHAR2(10) DEFAULT 'derived' NOT NULL CHECK (provenance='derived'),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
)
