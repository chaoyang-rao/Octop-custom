ALTER TABLE user_brief_subscriptions ADD COLUMN IF NOT EXISTS suggestion_card_sent_at BIGINT;

CREATE INDEX IF NOT EXISTS idx_user_brief_subscriptions_suggested_card
  ON user_brief_subscriptions(status, suggestion_card_sent_at, user_id);

UPDATE _schema_version SET version = 36;
