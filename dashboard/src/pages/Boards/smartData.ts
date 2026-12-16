import i18n from "../../i18n";
import { metricLabel, sourceLabel } from "./model";
import {
  metricSources,
  type BoardCard,
  type BoardTable,
  type DynamicCard,
  type SourceData,
} from "./types";

export function tableFromQuery(
  id: string,
  title: string,
  query: DynamicCard,
): BoardTable {
  return {
    id,
    title,
    source: query.source,
    scope: query.scope,
    columns: query.columns,
    rows: query.rows,
    fetchedAt: query.fetched_at,
    warnings: query.truncated ? [i18n.t("boards.dynamic.truncated")] : [],
  };
}

export function boardTables(
  cards: BoardCard[],
  data: SourceData[],
  queries: Map<string, DynamicCard | string>,
  notes: Record<string, string>,
  excluded: Set<string>,
  applied: Record<string, string>,
): Record<string, BoardTable> {
  const tables: Record<string, BoardTable> = Object.create(null);
  const t = (key: string) => i18n.t("boards.page." + key);
  for (const card of cards) {
    if (excluded.has(card.id)) continue;
    const title = card.title || card.metrics.map(metricLabel).join(" / ");
    if (card.recipe) {
      const query = queries.get(card.recipe);
      if (query && typeof query !== "string" && query.rows.length)
        tables[card.id] = tableFromQuery(card.id, title, query);
    } else if (card.metrics.length) {
      const sources = [...new Set(card.metrics.map((id) => metricSources[id]))];
      const records = sources.map((id) =>
        data.find((row) => row.source === id),
      );
      if (records.some((row) => !row || row.status === "unavailable")) continue;
      const rows = card.metrics.map((id) => {
        const source = data.find((item) => item.source === metricSources[id])!;
        const metric = source.metrics.find((item) => item.id === id);
        return [
          metricLabel(id),
          metric?.value ?? null,
          metric?.previous ?? null,
          metric?.unit ?? "",
          source.period,
          source.comparison,
        ];
      });
      if (!rows.some((row) => row[1] !== null || row[2] !== null)) continue;
      tables[card.id] = {
        id: card.id,
        title,
        source: sources.map(sourceLabel).join(" / "),
        scope: [...new Set(records.map((r) => r!.period))].join(" / "),
        columns: [
          t("metric"),
          t("current"),
          t("previous"),
          t("unit"),
          t("period"),
          t("comparison"),
        ],
        rows,
        fetchedAt: records.map((r) => r!.fetched_at ?? "").sort()[0],
        warnings: records.flatMap((r) => r!.warnings),
      };
    }
    const table = tables[card.id];
    if (table) {
      if (applied[card.id])
        table.scope = [table.scope, applied[card.id]]
          .filter(Boolean)
          .join(" · ");
      if (notes[card.id]) table.warnings = [...table.warnings, notes[card.id]];
    }
  }
  return tables;
}
