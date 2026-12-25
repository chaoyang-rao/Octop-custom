BEGIN;
CREATE TABLE IF NOT EXISTS chat_fault_details (
    fault_id INTEGER NOT NULL REFERENCES chat_faults(id) ON DELETE CASCADE,
    tool_name TEXT NOT NULL,
    detail_code TEXT NOT NULL,
    outcome TEXT NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    occurred_at BIGINT NOT NULL,
    PRIMARY KEY (fault_id, tool_name, detail_code)
);
UPDATE _schema_version SET version = 33;
COMMIT;
