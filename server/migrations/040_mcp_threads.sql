-- External client user identifiers are hashed, namespaced by token, inside this notebook.
CREATE TABLE mcp_threads (
    user_hash VARCHAR2(64) PRIMARY KEY,
    thread_id VARCHAR2(26) NOT NULL UNIQUE REFERENCES threads(id) ON DELETE CASCADE,
    actor VARCHAR2(200) NOT NULL
);
