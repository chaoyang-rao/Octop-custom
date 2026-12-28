CREATE TABLE IF NOT EXISTS proactive_onboarding (
    authority TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'not_started' CHECK (status IN (
        'not_started', 'channel_bound', 'events_verified', 'oauth_ready',
        'ready', 'already_onboarded_local', 'paused'
    )),
    hub_agent_id TEXT UNIQUE,
    app_id TEXT UNIQUE,
    credential_ref TEXT,
    channel_id TEXT UNIQUE,
    connector_id TEXT UNIQUE,
    tenant_key TEXT NOT NULL DEFAULT '',
    union_id TEXT NOT NULL DEFAULT '',
    open_id TEXT NOT NULL DEFAULT '',
    ws_verified_at INTEGER,
    dm_verified_at INTEGER,
    card_verified_at INTEGER,
    welcome_delivery_key TEXT UNIQUE,
    welcome_action TEXT UNIQUE,
    welcome_claimed_at INTEGER,
    welcome_message_id TEXT,
    snoozed_until INTEGER,
    dismissed INTEGER NOT NULL DEFAULT 0 CHECK (dismissed IN (0, 1)),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    push_time TEXT NOT NULL DEFAULT '08:30' CHECK (push_time IN ('08:30', '08:32', '08:34', '08:36')),
    PRIMARY KEY (authority, subject)
);

UPDATE _schema_version SET version = 39 WHERE version < 39;
