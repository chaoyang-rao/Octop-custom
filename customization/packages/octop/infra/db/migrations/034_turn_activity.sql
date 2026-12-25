BEGIN;
CREATE TABLE IF NOT EXISTS turn_activity (
    run_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    project_path TEXT NOT NULL,
    started_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    owner_process TEXT NOT NULL,
    outcome TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    retry_at BIGINT NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    duplicate_calls INTEGER NOT NULL DEFAULT 0,
    failed_calls INTEGER NOT NULL DEFAULT 0,
    tokens BIGINT NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS turn_activity_thread ON turn_activity(user_id,thread_id,started_at);
CREATE TABLE IF NOT EXISTS turn_reports (
    run_id TEXT NOT NULL REFERENCES turn_activity(run_id) ON DELETE CASCADE,
    job_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    execution_thread TEXT NOT NULL DEFAULT '',
    assignment TEXT NOT NULL,
    result TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(run_id, job_id)
);
CREATE TABLE IF NOT EXISTS workspace_versions (
    version_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    action TEXT NOT NULL,
    before_data BLOB,
    after_hash TEXT,
    byte_size BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS workspace_versions_scope ON workspace_versions(user_id,agent_id,thread_id,created_at);
UPDATE _schema_version SET version = 34;
COMMIT;
