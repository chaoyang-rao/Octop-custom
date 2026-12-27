BEGIN;

CREATE TABLE IF NOT EXISTS proactive_open_loops (
  loop_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  session_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  topic_fingerprint TEXT NOT NULL,
  domain TEXT NOT NULL,
  intent_summary TEXT NOT NULL,
  draft_markdown TEXT NOT NULL,
  evidence_ref TEXT NOT NULL,
  draft_valid_until INTEGER,
  last_user_at INTEGER NOT NULL,
  due_at INTEGER NOT NULL,
  next_check_at INTEGER NOT NULL,
  followup_count INTEGER NOT NULL DEFAULT 0 CHECK (followup_count BETWEEN 0 AND 1),
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','followed_up','closed','dismissed')),
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE (user_id, hub_agent_id, biz_date, topic_fingerprint),
  UNIQUE (user_id, hub_agent_id, loop_id)
);

CREATE TABLE IF NOT EXISTS proactive_findings (
  finding_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  loop_id TEXT,
  scenario_code TEXT NOT NULL,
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

CREATE TABLE IF NOT EXISTS proactive_rules (
  rule_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('mute_category','mute_source','accept_source','threshold','schedule')),
  target TEXT NOT NULL,
  value_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  UNIQUE (user_id, hub_agent_id, kind, target)
);

CREATE TABLE IF NOT EXISTS proactive_runs (
  run_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  slot_key TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running','done','failed')),
  lease_until INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE (user_id, hub_agent_id, slot_key)
);

CREATE TABLE IF NOT EXISTS proactive_deliveries (
  delivery_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  delivery_key TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('morning','intraday','afternoon','weekly','c7')),
  priority TEXT NOT NULL CHECK (priority IN ('P0','P1','P2','P3')),
  fingerprints_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('reserved','sent','failed')),
  created_at INTEGER NOT NULL,
  UNIQUE (user_id, hub_agent_id, delivery_key)
);

CREATE TABLE IF NOT EXISTS proactive_action_tokens (
  action_id TEXT NOT NULL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  hub_agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  finding_id TEXT NOT NULL,
  loop_id TEXT,
  action TEXT NOT NULL CHECK (action IN ('proactive_expand','proactive_done','proactive_mute_category',
                                        'proactive_mute_source','proactive_accept_source')),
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

CREATE INDEX IF NOT EXISTS idx_proactive_findings_status
  ON proactive_findings(user_id, hub_agent_id, status, valid_until, priority, updated_at);
CREATE INDEX IF NOT EXISTS idx_proactive_open_loops_due
  ON proactive_open_loops(user_id, hub_agent_id, biz_date, status, next_check_at);
CREATE INDEX IF NOT EXISTS idx_proactive_deliveries_date
  ON proactive_deliveries(user_id, hub_agent_id, biz_date, status);
CREATE INDEX IF NOT EXISTS idx_proactive_deliveries_created
  ON proactive_deliveries(user_id, hub_agent_id, created_at);
CREATE INDEX IF NOT EXISTS idx_proactive_actions_finding
  ON proactive_action_tokens(user_id, hub_agent_id, finding_id);

UPDATE _schema_version SET version = 37 WHERE version < 37;

COMMIT;
