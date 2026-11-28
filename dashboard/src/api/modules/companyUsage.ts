import { request } from "../request";

export interface CompanyUsageRow {
  user_id: number;
  member_name: string;
  model: string;
  requests: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_requests: number;
  last_used: number;
}
export interface CompanyUsageDay extends CompanyUsageRow {
  day: string;
  range_start: number;
  range_end: number;
  period: "current" | "previous";
}
export interface CompanyUsageSummary {
  scope: "company" | "self";
  range_start: number;
  range_end: number;
  previous_start: number;
  previous_end: number;
  generated_at: number;
  timezone: string;
  utc_offset: string;
  rows: CompanyUsageRow[];
  previous_rows: CompanyUsageRow[];
  daily: CompanyUsageDay[];
  previous_daily: CompanyUsageDay[];
  calendar: string[];
  day_windows: {
    day: string;
    range_start: number;
    range_end: number;
    previous_start: number;
    previous_end: number;
  }[];
  quotas: {
    user_id: number;
    member_name: string;
    quota: number;
    used: number;
  }[];
  can_manage_members: boolean;
  management_url?: string | null;
}
export interface CompanyUsageEstimate {
  request_id: string;
  ts: number;
  user_id: number;
  member_name: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  source: string;
}
export interface EstimateQuery {
  since: number;
  until: number;
  member_id?: number;
  model?: string;
  day?: string;
}
export const companyUsageApi = {
  summary: (query: string, signal: AbortSignal) =>
    request<CompanyUsageSummary>(`/enterprise/models/usage?${query}`, {
      signal,
    }),
  estimates: (query: EstimateQuery, page: number, signal: AbortSignal) => {
    const params = new URLSearchParams({
      since: String(query.since),
      until: String(query.until),
      offset: String((page - 1) * 10),
      limit: "10",
    });
    for (const [key, value] of Object.entries(query))
      if (value !== undefined) params.set(key, String(value));
    return request<{ total: number; rows: CompanyUsageEstimate[] }>(
      `/enterprise/models/usage/estimates?${params}`,
      { signal },
    );
  },
};
