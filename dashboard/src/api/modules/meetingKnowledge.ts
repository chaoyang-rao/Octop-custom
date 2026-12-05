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
const root = "/enterprise/meeting-knowledge";
export const DEPARTMENT_MEETINGS_REF = "enterprise:department-meetings";
export const meetingKnowledgeApi = {
  access: () => request<{ enabled: boolean; name: string }>(`${root}/access`),
  library: () => request<MeetingLibrary>(`${root}/library`),
  document: (id: string) =>
    request<{ text: string }>(`${root}/library/${encodeURIComponent(id)}`),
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
