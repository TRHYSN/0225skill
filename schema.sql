CREATE TABLE IF NOT EXISTS key_health (
    api_key_env TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    success_count INTEGER DEFAULT 0,
    fail_count INTEGER DEFAULT 0,
    last_used_at TEXT,
    last_fail_at TEXT,
    is_healthy INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    account_id    TEXT PRIMARY KEY,
    provider      TEXT    NOT NULL,
    access_token  TEXT    NOT NULL,
    refresh_token TEXT    NOT NULL,
    expires_at    REAL    NOT NULL,           -- Unix timestamp
    is_healthy    INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
