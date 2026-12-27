ALTER TABLE proactive_findings
  DROP CONSTRAINT IF EXISTS proactive_findings_scenario_code_check,
  ADD CONSTRAINT proactive_findings_scenario_code_check CHECK (scenario_code IN ('R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'C1', 'C2', 'C3', 'C4', 'C5', 'C6', 'C7', 'O1', 'O2', 'O3', 'O4', 'O5', 'E1', 'E2', 'E3', 'E4', 'E5'));

ALTER TABLE proactive_action_tokens
  DROP CONSTRAINT IF EXISTS proactive_action_tokens_action_check,
  ADD CONSTRAINT proactive_action_tokens_action_check CHECK (action IN ('proactive_expand','proactive_done','proactive_mute_category',
      'proactive_mute_source','proactive_accept_source','proactive_memory_keep','proactive_memory_disable')),
  ADD COLUMN IF NOT EXISTS memory_ids_json TEXT NOT NULL DEFAULT '[]';

ALTER TABLE proactive_deliveries ADD COLUMN IF NOT EXISTS weekly_category TEXT CHECK (weekly_category IN ('risk','loop','opportunity','efficiency'));

UPDATE _schema_version SET version = 38 WHERE version < 38;
