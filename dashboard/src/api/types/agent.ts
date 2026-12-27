export type ProcessProtocolVersion = "v1" | "v2" | "v3";

export interface AgentRequest {
  input: unknown;
  session_id?: string | null;
  user_id?: string | null;
  channel?: string | null;
  [key: string]: unknown;
}

export interface TurnInput {
  role?: string;
  content: unknown;
  metadata?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TurnRequest {
  turn_id?: string | null;
  inputs: TurnInput[];
  stream?: boolean;
  session_id?: string | null;
  user_id?: string | null;
  peer_user_id?: string | null;
  canonical_user_id?: string | null;
  channel?: string | null;
  model?: string | null;
  top_p?: number | null;
  temperature?: number | null;
  max_tokens?: number | null;
  tools?: unknown;
  context?: Record<string, unknown> | null;
  delivery?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TurnEvent {
  type: string;
  turn_id: string;
  sequence_number?: number | null;
  message_id?: string | null;
  role?: string | null;
  delta?: unknown;
  content?: unknown[];
  data?: unknown;
  usage?: Record<string, unknown> | null;
  metadata?: Record<string, unknown> | null;
  error?: Record<string, unknown> | string | null;
  [key: string]: unknown;
}

export interface AgentsRunningConfig {
  max_iters: number;
  max_input_length: number;
}

export interface HeartbeatConfig {
  enabled: boolean;
  every: string;
  target: string;
  active_hours_enabled: boolean;
  active_hours_start: string;
  active_hours_end: string;
}

export interface ProactiveConfig {
  enabled: boolean;
  every: string;
  target: string;
  // Backend serializes with by_alias=True → camelCase field names
  cooldown_hours?: number;
  cooldownHours?: number;
  active_hours?: { start?: string; end?: string } | null;
  activeHours?: { start?: string; end?: string } | null;
  quiet_hours?: { start?: string; end?: string } | null;
  quietHours?: { start?: string; end?: string } | null;
  daily_analysis_time?: string;
  dailyAnalysisTime?: string;
}

/** Proactive-care push config for the /api/agents/{id}/proactive-care endpoint. */
export interface ProactiveCareConfig {
  enabled: boolean;
  /** Active-window start in HH:MM format, such as "09:00". */
  active_hours_start: string;
  /** Active-window end in HH:MM format, such as "22:00". */
  active_hours_end: string;
  /** Minimum interval between pushes, in integer hours, >= 1. */
  min_interval_hours: number;
  /** Maximum interval between pushes, in integer hours, >= min_interval_hours. */
  max_interval_hours: number;
  /**
   * Episode filter.
   * null or omitted = all episodes.
   * { emotions: string[] } = filter by emotion ("positive" | "neutral" | "negative").
   */
  episode_filter?: { emotions: string[] } | null;
}

export interface UserBriefPreferences {
  user_id: number;
  agent_id: string;
  preferences: Record<string, unknown>;
  daily_brief_enabled: boolean;
  push_time: string;
  weekdays_only: boolean;
  only_on_anomaly: boolean;
  delivery_channel: "auto" | "feishu" | "web";
  user_edited: boolean;
  timezone: string;
  updated_at: number;
}

export interface UserBriefSubscription {
  subscription_id: string;
  user_id: number;
  agent_id: string;
  template_key: string;
  template_title: string;
  canonical_prompt: string;
  tool_blueprint: Array<{
    tool: string;
    args_template?: Record<string, unknown>;
  }>;
  hit_count: number;
  last_asked_at: number;
  status: "candidate" | "suggested" | "subscribed" | "dismissed";
  suggested_at: number | null;
  confirmed_at: number | null;
  last_pushed_at: number | null;
  created_at: number;
  updated_at: number;
}

export interface UserBriefSubscriptionsResponse {
  user_id: number;
  agent_id: string;
  items: UserBriefSubscription[];
  suggested: UserBriefSubscription[];
  subscribed: UserBriefSubscription[];
  digest_count: number;
  latest_push: {
    push_id: string;
    biz_date: string;
    status: string;
    delivery_channel: string;
    session_key: string;
    summary_preview: string;
    created_at: number;
  } | null;
}

export interface UserBriefDryRunResult {
  user_id: number;
  agent_id: string;
  biz_date: string;
  status: string;
  delivered: boolean;
  dry_run: boolean;
  has_anomaly: boolean;
  delivery_channel: string;
  session_key: string;
  brief_text: string;
  preview?: {
    expert_name: string;
    aggregate?: boolean;
    preference: string;
    sections: Array<{
      kind: "anomaly" | "stable";
      metrics: Array<{ title: string; lines: string[]; source?: string }>;
    }>;
    notes: string[];
  } | null;
  items: Array<Record<string, unknown>>;
  error: string | null;
}
