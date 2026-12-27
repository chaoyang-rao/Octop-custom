BEGIN;

ALTER TABLE proactive_action_tokens RENAME TO proactive_action_tokens_v37;
ALTER TABLE proactive_findings RENAME TO proactive_findings_v37;

CREATE TABLE proactive_findings (
  finding_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  loop_id TEXT,
  scenario_code TEXT NOT NULL CHECK (scenario_code IN ('R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'C1', 'C2', 'C3', 'C4', 'C5', 'C6', 'C7', 'O1', 'O2', 'O3', 'O4', 'O5', 'E1', 'E2', 'E3', 'E4', 'E5')),
  category TEXT NOT NULL CHECK (category IN ('risk','loop','opportunity','efficiency')),
  priority TEXT NOT NULL CHECK (priority IN ('P0','P1','P2','P3')),
  source_id TEXT NOT NULL,
  source_name TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL,
  draft_markdown TEXT NOT NULL DEFAULT '',
  evidence_meta TEXT NOT NULL,
  confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  impact REAL NOT NULL CHECK (impact BETWEEN 0 AND 1),
  valid_until INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','expanded','done','muted_category','muted_source','dismissed')),
  helpful_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  revision INTEGER NOT NULL DEFAULT 0,
  UNIQUE (user_id, hub_agent_id, fingerprint),
  UNIQUE (user_id, hub_agent_id, finding_id),
  FOREIGN KEY (user_id, hub_agent_id, loop_id)
    REFERENCES proactive_open_loops(user_id, hub_agent_id, loop_id) ON DELETE CASCADE
);

CREATE TABLE proactive_action_tokens (
  action_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  finding_id TEXT NOT NULL,
  loop_id TEXT,
  action TEXT NOT NULL CHECK (action IN ('proactive_expand','proactive_done','proactive_mute_category',
      'proactive_mute_source','proactive_accept_source','proactive_memory_keep','proactive_memory_disable')),
  memory_ids_json TEXT NOT NULL DEFAULT '[]',
  channel_id TEXT NOT NULL,
  message_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','stale')),
  expires_at INTEGER NOT NULL,
  finding_revision INTEGER NOT NULL,
  rule_revision INTEGER NOT NULL,
  FOREIGN KEY (user_id, hub_agent_id, finding_id)
    REFERENCES proactive_findings(user_id, hub_agent_id, finding_id) ON DELETE CASCADE,
  FOREIGN KEY (user_id, hub_agent_id, loop_id)
    REFERENCES proactive_open_loops(user_id, hub_agent_id, loop_id) ON DELETE CASCADE
);

INSERT INTO proactive_findings SELECT * FROM proactive_findings_v37;
INSERT INTO proactive_action_tokens
  (action_id,user_id,hub_agent_id,finding_id,loop_id,action,channel_id,message_id,
   status,expires_at,finding_revision,rule_revision)
SELECT action_id,user_id,hub_agent_id,finding_id,loop_id,action,channel_id,message_id,
       status,expires_at,finding_revision,rule_revision FROM proactive_action_tokens_v37;

DROP TABLE proactive_action_tokens_v37;
DROP TABLE proactive_findings_v37;

CREATE INDEX idx_proactive_findings_status
  ON proactive_findings(user_id, hub_agent_id, status, valid_until, priority, updated_at);
CREATE INDEX idx_proactive_actions_finding
  ON proactive_action_tokens(user_id, hub_agent_id, finding_id);

ALTER TABLE proactive_deliveries ADD COLUMN weekly_category TEXT CHECK (weekly_category IN ('risk','loop','opportunity','efficiency'));

UPDATE _schema_version SET version = 38 WHERE version < 38;

COMMIT;
