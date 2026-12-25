import { request, requestBlob } from "../request";
export type Hit = {
  document_id: string;
  filename: string;
  ordinal: number;
  passage: string;
  matched: string;
  vector_rank: number | null;
  keyword_rank: number | null;
  score: number;
  reranked: boolean;
};
export type Ranker = { provider_id: string; model: string; provider: string };
export type Ranking = {
  enabled: boolean;
  usable: boolean;
  provider_id: string;
  model: string;
  options: Ranker[];
};
export type Run = {
  run_id: string;
  revision: number;
  outcome: string;
  started_at: number;
  retry_at: number;
  retry_count: number;
  tool_calls: number;
  failed_calls: number;
  duplicate_calls: number;
  tokens: number;
  reports: { job_id: string; agent_id: string; state: string; name: string }[];
  actions: string[];
  answer: string;
};
export type Pending = {
  thread_id: string;
  agent_id: string;
  name: string;
  title: string;
  outcome: string;
  started_at: number;
};
export type Version = {
  version_id: string;
  path: string;
  created_at: number;
  action: string;
  byte_size: number;
  has_before: boolean;
  run_id: string;
};
export type CostLine = {
  agent_id: string;
  expert: string;
  thread_id: string;
  title: string;
  task_id: string;
  source: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  model_calls: number;
  total_tokens: number;
};
export type Signal = {
  run_id: string;
  agent_id: string;
  thread_id: string;
  outcome: string;
  started_at: number;
  tokens: number;
  input_tokens: number;
  retry_count: number;
  duplicate_calls: number;
  failed_calls: number;
};
export type Analysis = { usage: CostLine[]; signals: Signal[] };
const path = (a: string, t: string) =>
  `/agents/${encodeURIComponent(a)}/threads/${encodeURIComponent(t)}`;
const post = (data: unknown) => ({
  method: "POST",
  body: JSON.stringify(data),
});
export const activityApi = {
  test: (kb: string, query: string) =>
    request<Hit[]>(
      `/knowledge-bases/${encodeURIComponent(kb)}/hit-test`,
      post({ query }),
    ),
  ranking: () => request<Ranking>("/knowledge-bases/rerank-settings"),
  setRanker: (selected?: Ranker) =>
    request("/knowledge-bases/rerank-settings", {
      method: "PUT",
      body: JSON.stringify({
        enabled: !!selected,
        provider_id: selected?.provider_id ?? "",
        model: selected?.model ?? "",
      }),
    }),
  run: (a: string, t: string) => request<Run | null>(path(a, t) + "/activity"),
  recover: (a: string, t: string, r: Run, action: string, job_id = "") =>
    request<{ answer: string }>(
      path(a, t) + "/recover",
      post({ run_id: r.run_id, revision: r.revision, action, job_id }),
    ),
  pending: () => request<Pending[]>("/activity/pending"),
  versions: (a: string, t: string) =>
    request<Version[]>(path(a, t) + "/versions"),
  download: (a: string, t: string, id: string) =>
    requestBlob(path(a, t) + "/versions/" + encodeURIComponent(id)),
  restore: (a: string, t: string, id: string) =>
    request<void>(
      path(a, t) + "/versions/" + encodeURIComponent(id) + "/restore",
      post({}),
    ),
  usage: (window: string, uid?: number) =>
    request<Analysis>(
      "/usage/analysis?window=" +
        encodeURIComponent(window) +
        (uid ? "&as_user=" + uid : ""),
    ),
};
