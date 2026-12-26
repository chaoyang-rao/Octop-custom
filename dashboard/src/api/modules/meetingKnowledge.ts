import { request, requestBlob } from "../request";

export interface MeetingConfig {
  enabled: boolean;
  name: string;
  kb_id: string;
  user_ids: number[];
  group_ids: string[];
  owner_user_id: number;
}
export interface MeetingRecord {
  id: string;
  meeting_id: string;
  status: string;
  updated_at: number;
  sentence_count: number | null;
  source_count: number;
  error: string | null;
  summary_doc_id: string | null;
  transcript_doc_id: string | null;
}
export interface MeetingAdminState {
  etag: string;
  config: MeetingConfig;
  meetings: MeetingRecord[];
}
export interface MeetingLibrary {
  name: string;
  files: { id: string; path: string }[];
}
export interface MeetingNoteNode {
  id: string;
  kind: "note" | "tag" | "unresolved";
  label: string;
  document_id: string | null;
  path: string | null;
}
export interface MeetingNoteEdge {
  source: string;
  target: string;
  kind: "link" | "tag" | "meeting";
}
export interface MeetingNoteGraph {
  kb_id: string;
  name: string;
  revision: string;
  note_count: number;
  nodes: MeetingNoteNode[];
  edges: MeetingNoteEdge[];
}
export interface MeetingTodo {
  id: string;
  title: string;
  owner: string;
  due_date: string;
  status: "open" | "done" | string;
  meeting_id: string;
  source_doc_id: string;
  source_kind: string;
  excerpt: string;
  kind: "upcoming" | "due" | "overdue" | null;
  created_on: string;
}
export interface MeetingTodoCandidate {
  title: string;
  owner: string;
  due_date: string;
  excerpt: string;
  duplicate: boolean;
  meeting_id: string;
}
export interface MeetingTodoList {
  access: boolean;
  today: string;
  timezone: string;
  items: MeetingTodo[];
}
const root = "/enterprise/meeting-knowledge";
export const DEPARTMENT_MEETINGS_REF = "enterprise:department-meetings";
export const meetingKnowledgeApi = {
  access: () => request<{ enabled: boolean; name: string }>(`${root}/access`),
  library: () => request<MeetingLibrary>(`${root}/library`),
  document: (id: string) =>
    request<{ text: string }>(`${root}/library/${encodeURIComponent(id)}`),
  graph: () => request<MeetingNoteGraph>(`${root}/graph`),
  todos: () => request<MeetingTodoList>(`${root}/todos`),
  todoSummaries: () =>
    request<{
      name: string;
      files: { id: string; path: string; meeting_id: string }[];
    }>(`${root}/todos/summaries`),
  extractTodos: (body: { document_id?: string; text?: string }) =>
    request<{
      today: string;
      timezone: string;
      meeting_id: string;
      source_kind: string;
      source_doc_id: string;
      candidates: MeetingTodoCandidate[];
    }>(`${root}/todos/extract`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  confirmTodos: (
    items: {
      title: string;
      owner: string;
      due_date: string;
      meeting_id: string;
      source_doc_id?: string;
      excerpt?: string;
    }[],
  ) =>
    request<{ items: MeetingTodo[]; skipped: number }>(`${root}/todos`, {
      method: "POST",
      body: JSON.stringify({ items }),
    }),
  patchTodo: (
    id: string,
    body: {
      title?: string;
      owner?: string;
      due_date?: string;
      status?: "open" | "done";
      postpone_days?: number;
    },
  ) =>
    request<MeetingTodo>(`${root}/todos/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  todoReminders: () => request<MeetingTodoList>(`${root}/todos/reminders`),
  ackTodoReminders: (ids: string[]) =>
    request<{ acked: number }>(`${root}/todos/reminders/ack`, {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  admin: () => request<MeetingAdminState>(`${root}/admin`),
  save: (config: MeetingConfig, expected_etag: string) =>
    request<MeetingAdminState>(`${root}/admin`, {
      method: "PUT",
      body: JSON.stringify({ config, expected_etag }),
    }),
  retry: (id: string) =>
    request(`${root}/admin/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    }),
  issueToken: () =>
    request<{ token: string; expires_at: number; scope: string }>(
      `${root}/vault-token`,
      { method: "POST" },
    ),
  revokeToken: (token: string) =>
    request(`${root}/vault-token/revoke`, {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  plugin: () => requestBlob(`${root}/obsidian-plugin`),
};
