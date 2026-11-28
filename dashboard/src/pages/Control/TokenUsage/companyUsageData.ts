import type { CompanyUsageRow } from "../../../api/modules/companyUsage";

export type CompanyUsageView = "detail" | "member" | "model";
export const usageMetrics = [
  "requests",
  "input_tokens",
  "output_tokens",
  "total_tokens",
] as const;
export type UsageMetric = (typeof usageMetrics)[number];
export interface UsageDisplayRow extends CompanyUsageRow {
  key: string;
  share: number;
}

export function filterCompanyRows<T extends CompanyUsageRow>(
  rows: readonly T[],
  member?: number,
  model?: string,
): T[] {
  return rows.filter(
    (row) =>
      (member === undefined || row.user_id === member) &&
      (!model || row.model === model),
  );
}

export function usageTotals(rows: readonly CompanyUsageRow[]) {
  return Object.fromEntries(
    usageMetrics.map((key) => [
      key,
      rows.reduce((sum, row) => sum + row[key], 0),
    ]),
  ) as Record<UsageMetric, number>;
}

export function groupCompanyRows(
  rows: readonly CompanyUsageRow[],
  view: CompanyUsageView,
): UsageDisplayRow[] {
  const groups = new Map<string, UsageDisplayRow>();
  const total = rows.reduce((sum, row) => sum + row.total_tokens, 0);
  for (const row of rows) {
    const key =
      view === "member"
        ? `user:${row.user_id}`
        : view === "model"
        ? `model:${row.model}`
        : JSON.stringify([row.user_id, row.model]);
    if (!groups.has(key))
      groups.set(key, {
        ...row,
        key,
        share: 0,
        requests: 0,
        input_tokens: 0,
        output_tokens: 0,
        total_tokens: 0,
        estimated_requests: 0,
        last_used: 0,
      });
    const target = groups.get(key)!;
    for (const field of [...usageMetrics, "estimated_requests"] as const)
      target[field] += row[field];
    target.last_used = Math.max(target.last_used, row.last_used);
  }
  return [...groups.values()]
    .map((row) => ({
      ...row,
      share: total ? (row.total_tokens / total) * 100 : 0,
    }))
    .sort(
      (a, b) => b.total_tokens - a.total_tokens || a.key.localeCompare(b.key),
    );
}

export function usageChange(
  current: number,
  previous: number,
): number | "new" | null {
  if (!previous) return current ? "new" : null;
  return ((current - previous) / previous) * 100;
}

export function usageGrowth(
  current: readonly UsageDisplayRow[],
  previous: readonly CompanyUsageRow[],
  view: CompanyUsageView,
) {
  const baseline = new Map(
    groupCompanyRows(previous, view).map((row) => [row.key, row.total_tokens]),
  );
  return new Set(
    current
      .filter((row) => {
        const before = baseline.get(row.key) || 0;
        return (
          before > 0 &&
          row.total_tokens >= 10_000 &&
          row.total_tokens >= before * 2
        );
      })
      .map((row) => row.key),
  );
}

/** Escape untrusted labels as literal spreadsheet values, including leading whitespace. */
export function usageCsv(
  rows: readonly (readonly (string | number)[])[],
): string {
  return (
    "\ufeff" +
    rows
      .map((row) =>
        row
          .map((value) => {
            let text = String(value);
            if (
              typeof value === "string" &&
              /^(?:\s*[=+\-@]|[\t\r])/.test(text)
            )
              text = "'" + text;
            return '"' + text.replaceAll('"', '""') + '"';
          })
          .join(","),
      )
      .join("\r\n")
  );
}
