import { request } from "../request";

const ROOT = "/briefs/proactive/onboarding";
export const FEISHU_PERSONAL_SOURCES = [
  "calendar",
  "meetings",
  "messages",
  "tasks",
] as const;

export type FeishuPersonalSource = (typeof FEISHU_PERSONAL_SOURCES)[number];
export type OnboardingMode = "cloud" | "local";

export type OnboardingStage =
  | "not_started"
  | "channel_bound"
  | "events_verified"
  | "oauth_ready"
  | "ready"
  | "already_onboarded_local"
  | "paused";

export interface EligibleOnboarding {
  eligible: true;
  mode: OnboardingMode;
  auto_prompt: boolean;
  status: OnboardingStage;
  push_time: string;
  permissions: { scopes: { tenant: string[]; user: string[] } };
  links: { create: string; permissions?: string; events?: string };
  ws_connected: boolean;
  dm_verified: boolean;
  card_verified: boolean;
  welcome_sent: boolean;
  welcome_uncertain: boolean;
  local_migration_available?: boolean;
}

export type OnboardingStatus =
  | { eligible: false; auto_prompt: false }
  | EligibleOnboarding;

export interface FeishuDeviceAttempt {
  attempt_id: string;
  status:
    | "pending"
    | "cancelled"
    | "expired"
    | "identity_mismatch"
    | "sources_unavailable"
    | "awaiting_confirmation"
    | "ready"
    | "failed";
  expires_at: number;
  verification_url: string | null;
  user_code: string | null;
  sources: Partial<Record<FeishuPersonalSource, boolean>>;
}

export interface BotCredentials {
  app_id: string;
  app_secret: string;
}

function modeHeaders(mode: OnboardingMode) {
  return { "X-Octop-Onboarding-Mode": mode };
}

function post<T>(
  path: string,
  mode: OnboardingMode,
  signal?: AbortSignal,
  body?: object,
) {
  return request<T>(ROOT + path, {
    method: "POST",
    signal,
    headers: modeHeaders(mode),
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
}

function status(signal?: AbortSignal) {
  return request<OnboardingStatus>(ROOT, { cache: "no-store", signal });
}

function bind(
  credentials: BotCredentials,
  mode: OnboardingMode,
  signal?: AbortSignal,
) {
  return post<OnboardingStatus>("/bind", mode, signal, credentials);
}

function reminder(
  action: "snooze" | "dismiss" | "pause" | "resume",
  mode: OnboardingMode,
  signal?: AbortSignal,
) {
  return post<OnboardingStatus>("/reminder", mode, signal, { mode: action });
}

export const proactiveOnboardingApi = {
  status,
  // The phase-one API uses GET status for a refresh and its existing bind
  // transition for the explicit local-to-cloud migration.
  refresh: status,
  bind,
  migrateCloud: bind,
  snooze: (mode: OnboardingMode, signal?: AbortSignal) =>
    reminder("snooze", mode, signal),
  dismiss: (mode: OnboardingMode, signal?: AbortSignal) =>
    reminder("dismiss", mode, signal),
  pause: (mode: OnboardingMode, signal?: AbortSignal) =>
    reminder("pause", mode, signal),
  resume: (mode: OnboardingMode, signal?: AbortSignal) =>
    reminder("resume", mode, signal),
  oauthStart: (mode: OnboardingMode, signal?: AbortSignal) =>
    post<FeishuDeviceAttempt>("/oauth/start", mode, signal),
  oauthStatus: (
    attemptId: string,
    mode: OnboardingMode,
    signal?: AbortSignal,
  ) =>
    request<FeishuDeviceAttempt>(
      `${ROOT}/oauth/status/${encodeURIComponent(attemptId)}`,
      { cache: "no-store", signal, headers: modeHeaders(mode) },
    ),
  resumeWelcome: (mode: OnboardingMode, signal?: AbortSignal) =>
    post<OnboardingStatus>("/welcome", mode, signal),
};
