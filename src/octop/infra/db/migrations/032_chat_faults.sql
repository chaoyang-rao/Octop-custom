BEGIN;
ALTER TABLE feedback ADD COLUMN diagnosis_id TEXT;
CREATE TABLE IF NOT EXISTS chat_faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    author_name TEXT NOT NULL,
    diagnosis_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    code TEXT NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    occurred_at BIGINT NOT NULL,
    client_version TEXT NOT NULL,
    client_platform TEXT NOT NULL,
    UNIQUE(user_id, diagnosis_id, stage, code)
);
CREATE INDEX IF NOT EXISTS idx_chat_faults_recent ON chat_faults(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_chat_faults_diagnosis ON chat_faults(diagnosis_id);
UPDATE _schema_version SET version = 32;
COMMIT;
