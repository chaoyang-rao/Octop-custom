BEGIN;

CREATE TABLE IF NOT EXISTS user_expert_preferences (
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  agent_id            TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  preferences_json    TEXT NOT NULL DEFAULT '{}',
  daily_brief_enabled INTEGER NOT NULL DEFAULT 0,
  push_time           TEXT NOT NULL DEFAULT '08:30',
  weekdays_only       INTEGER NOT NULL DEFAULT 1,
  only_on_anomaly     INTEGER NOT NULL DEFAULT 0,
  delivery_channel    TEXT NOT NULL DEFAULT 'auto',
  user_edited         INTEGER NOT NULL DEFAULT 0,
  updated_at          INTEGER NOT NULL,
  PRIMARY KEY (user_id, agent_id)
);

CREATE INDEX IF NOT EXISTS idx_user_expert_preferences_enabled
  ON user_expert_preferences(daily_brief_enabled, user_id, agent_id);

CREATE TABLE IF NOT EXISTS user_query_digests (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  digest_id           TEXT NOT NULL UNIQUE,
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  agent_id            TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  thread_id           TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
  message_seq         INTEGER NOT NULL,
  template_key        TEXT NOT NULL,
  template_title      TEXT NOT NULL,
  question_summary    TEXT NOT NULL,
  answer_summary      TEXT NOT NULL DEFAULT '',
  tool_blueprint_json TEXT NOT NULL DEFAULT '[]',
  asked_at            INTEGER NOT NULL,
  created_at          INTEGER NOT NULL,
  UNIQUE (user_id, agent_id, thread_id, message_seq)
);

CREATE INDEX IF NOT EXISTS idx_user_query_digests_scope_asked
  ON user_query_digests(user_id, agent_id, asked_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_query_digests_scope_tpl
  ON user_query_digests(user_id, agent_id, template_key, asked_at DESC);

CREATE TABLE IF NOT EXISTS user_brief_subscriptions (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  subscription_id     TEXT NOT NULL UNIQUE,
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  agent_id            TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  template_key        TEXT NOT NULL,
  template_title      TEXT NOT NULL,
  canonical_prompt    TEXT NOT NULL,
  tool_blueprint_json TEXT NOT NULL DEFAULT '[]',
  hit_count           INTEGER NOT NULL DEFAULT 0,
  last_asked_at       INTEGER NOT NULL DEFAULT 0,
  status              TEXT NOT NULL DEFAULT 'candidate',
  suggested_at        INTEGER,
  confirmed_at        INTEGER,
  last_pushed_at      INTEGER,
  created_at          INTEGER NOT NULL,
  updated_at          INTEGER NOT NULL,
  UNIQUE (user_id, agent_id, template_key)
);

CREATE INDEX IF NOT EXISTS idx_user_brief_subscriptions_scope_status
  ON user_brief_subscriptions(user_id, agent_id, status, hit_count DESC);

CREATE TABLE IF NOT EXISTS user_brief_push_logs (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  push_id             TEXT NOT NULL UNIQUE,
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  agent_id            TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
  biz_date            TEXT NOT NULL,
  status              TEXT NOT NULL,
  delivery_channel    TEXT NOT NULL DEFAULT '',
  session_key         TEXT NOT NULL DEFAULT '',
  summary_preview     TEXT NOT NULL DEFAULT '',
  created_at          INTEGER NOT NULL,
  UNIQUE (user_id, agent_id, biz_date)
);

CREATE INDEX IF NOT EXISTS idx_user_brief_push_logs_scope_date
  ON user_brief_push_logs(user_id, agent_id, biz_date DESC);

CREATE TABLE IF NOT EXISTS user_brief_cursors (
  thread_id           TEXT PRIMARY KEY REFERENCES threads(thread_id) ON DELETE CASCADE,
  last_message_seq    INTEGER NOT NULL DEFAULT 0,
  updated_at          INTEGER NOT NULL
);

UPDATE _schema_version SET version = 35;

COMMIT;
