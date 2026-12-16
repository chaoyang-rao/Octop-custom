import type { WidgetSpec } from "../types/boardWidget";
import type {
  SourceId,
  SourceData,
  DynamicCard,
  BoardPlan,
  BoardPoint,
  BoardTable,
  BoardEdit,
  BoardEditInput,
} from "../types/boards";
import { request } from "../request";

export async function fetchBoardMetrics(
  sources: SourceId[],
  signal?: AbortSignal,
): Promise<SourceData[]> {
  if (!sources.length) return [];
  const params = new URLSearchParams({
    sources: [...new Set(sources)].join(","),
  });
  const result = await request<{ sources: SourceData[] }>(
    `/boards/metrics?${params}`,
    { signal, cache: "no-store" },
  );
  return result.sources;
}

export function previewBoard(prompt: string, signal?: AbortSignal) {
  return request<BoardPlan>("/boards/plan", {
    method: "POST",
    body: JSON.stringify({ prompt }),
    cache: "no-store",
    signal,
  });
}

export function refreshBoardCard(
  recipe: string,
  signal: AbortSignal,
  allRows = false,
) {
  return request<DynamicCard>("/boards/refresh", {
    method: "POST",
    body: JSON.stringify(allRows ? { recipe, all_rows: true } : { recipe }),
    cache: "no-store",
    signal,
  });
}

export function previewBoardEdit(body: BoardEditInput, signal: AbortSignal) {
  return request<BoardEdit>("/boards/edit", {
    method: "POST",
    body: JSON.stringify(body),
    cache: "no-store",
    signal,
  });
}

function widgetFields(table: BoardTable) {
  const numeric = table.columns.filter(
    (_, i) =>
      table.rows.some((row) => typeof row[i] === "number") &&
      table.rows.every((row) => row[i] == null || typeof row[i] === "number"),
  );
  return { columns: table.columns, numeric };
}

export function generateWidgetCode(
  prompt: string,
  table: BoardTable,
  signal: AbortSignal,
  previous?: string,
  error?: string,
) {
  return request<{ title: string; code: string }>("/boards/widget-code", {
    method: "POST",
    cache: "no-store",
    signal,
    body: JSON.stringify({ prompt, ...widgetFields(table), previous, error }),
  });
}

export function generateWidget(
  prompt: string,
  table: BoardTable,
  signal: AbortSignal,
) {
  return request<WidgetSpec>("/boards/widget", {
    method: "POST",
    cache: "no-store",
    signal,
    body: JSON.stringify({ prompt, ...widgetFields(table) }),
  });
}

export function askBoard(
  prompt: string,
  tables: BoardTable[],
  signal: AbortSignal,
  point?: BoardPoint,
  history: { role: "user" | "assistant"; text: string }[] = [],
  lookup = false,
) {
  const selection = point && {
    field: point.field,
    value: point.value,
    row: point.row,
    scope: point.scope,
    source: point.source,
  };
  return request<{ answer: string; warnings: string[] }>("/boards/ask", {
    method: "POST",
    cache: "no-store",
    signal,
    body: JSON.stringify({
      prompt,
      tables: tables.map(
        ({ title, source, scope, columns, rows, fetchedAt, warnings }) => ({
          title,
          source,
          scope,
          columns,
          rows,
          fetchedAt,
          warnings,
        }),
      ),
      point: selection,
      history: history
        .slice(-6)
        .map(({ role, text }) => ({ role, text: text.slice(0, 2000) })),
      lookup,
    }),
  });
}

export function generatePageCode(
  prompt: string,
  tables: Record<string, BoardTable>,
  signal: AbortSignal,
  previous?: string,
  error?: string,
) {
  const schemas = Object.entries(tables).map(([key, table]) => ({
    key,
    title: table.title,
    ...widgetFields(table),
  }));
  return request<{ title: string; code: string }>("/boards/page-code", {
    method: "POST",
    cache: "no-store",
    signal,
    body: JSON.stringify({ prompt, tables: schemas, previous, error }),
  });
}
