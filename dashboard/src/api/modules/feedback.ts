import { request } from "../request";

export type FeedbackStatus = "new" | "in_progress" | "resolved";
export type FeedbackKind = "problem" | "suggestion" | "other";
export const faultCodes = [
  "connect_failed",
  "interrupted",
  "timeout",
  "rate_limit",
  "permission_denied",
  "authentication",
  "insufficient_balance",
  "provider_unavailable",
  "context_length",
  "tool_failed",
  "response_failed",
] as const;
export type FaultCode = (typeof faultCodes)[number];
export type FaultStage = "connection" | "response" | "model" | "tool";
export type FaultDetail =
  | ""
  | "tool_schema_not_loaded"
  | "tool_not_authorized"
  | "path_not_found"
  | "windows_absolute_path"
  | "windows_shell_syntax"
  | "command_failed"
  | "invalid_arguments"
  | "tool_error"
  | "access_denied"
  | "tool_timeout";
export interface ChatFault {
  tool_name?: string;
  detail_code?: FaultDetail;
  outcome?: "unknown" | "recovered" | "partial" | "failed";
  diagnosis_id: string;
  stage: FaultStage;
  code: FaultCode;
  elapsed_ms: number;
  occurred_at: number;
  client_version: string;
}
export interface ChatFaultRecord extends ChatFault {
  id: number;
  user_id: number;
  author_name: string;
  client_platform: "macos" | "windows" | "linux" | "web" | "";
}
export interface FeedbackSection {
  key: string;
  label_key: string;
  path: string;
}
export interface FeedbackOptions {
  sections: FeedbackSection[];
  destination: "company" | "local";
  local_admin: boolean;
}
export interface FeedbackRecord {
  feedback_id: string;
  author_name: string;
  section: string;
  kind: FeedbackKind;
  title: string;
  content: string;
  client_version: string;
  client_platform: string;
  diagnosis_id?: string | null;
  status: FeedbackStatus;
  reply: string;
  revision: number;
  created_at: number;
  updated_at: number;
}
export interface FeedbackList {
  items: FeedbackRecord[];
  total: number;
  limit: number;
  offset: number;
}
export interface FeedbackDraft {
  submission_key: string;
  section: string;
  kind: FeedbackKind;
  title: string;
  content: string;
  client_version: string;
  client_platform: string;
  diagnosis_id?: string;
}
export interface FeedbackFilter {
  section?: string;
  status?: FeedbackStatus;
  q?: string;
  limit?: number;
  offset?: number;
}
const root = (company: boolean) =>
  company ? "/enterprise/feedback" : "/feedback";
export const feedbackApi = {
  reportChatFault: (fault: ChatFault, signal: AbortSignal) =>
    request<void>("/feedback/chat-faults", {
      method: "POST",
      body: JSON.stringify(fault),
      signal,
    }),
  chatFaults: (query: URLSearchParams, signal: AbortSignal) =>
    request<{ items: ChatFaultRecord[]; total: number }>(
      `/enterprise/feedback/chat-faults?${query}`,
      { signal },
    ),
  options: (company = false) =>
    request<FeedbackOptions>(`${root(company)}/options`),
  submit: (draft: FeedbackDraft) =>
    request<FeedbackRecord>("/feedback", {
      method: "POST",
      body: JSON.stringify(draft),
    }),
  mine: () => request<FeedbackList>("/feedback/mine?limit=20"),
  list: (filter: FeedbackFilter, company = false) => {
    const query = new URLSearchParams();
    Object.entries(filter).forEach(([key, value]) => {
      if (value !== undefined && value !== "") query.set(key, String(value));
    });
    return request<FeedbackList>(`${root(company)}/admin?${query.toString()}`);
  },
  update: (
    row: FeedbackRecord,
    status: FeedbackStatus,
    reply: string,
    company = false,
  ) =>
    request<FeedbackRecord>(
      `${root(company)}/admin/${encodeURIComponent(row.feedback_id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          expected_revision: row.revision,
          status,
          reply,
        }),
      },
    ),
};

/** Specific sections such as channels win over the generic personalization pane. */
export function sectionForPath(
  sections: FeedbackSection[],
  pathname: string,
): string {
  return (
    [...sections]
      .filter(
        (section) =>
          section.path !== "/" &&
          (pathname === section.path ||
            pathname.startsWith(section.path + "/")),
      )
      .sort((a, b) => b.path.length - a.path.length)[0]?.key ?? "general"
  );
}
