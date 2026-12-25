import type { TFunction } from "i18next";
import type {
  BoardMonitor,
  MonitorInput,
  MonitorTerm,
} from "../../api/types/boardMonitors";
import { cardTitle } from "./BoardData";
import { metricLabel } from "./model";
import type { Board, BoardTable, MetricId } from "./types";

export type MonitorSource = {
  id: string;
  label: string;
  title: string;
  metrics: MetricId[];
  recipe?: string;
  table?: BoardTable;
};

/** A linked widget keeps its own card identity but uses the underlying read-only query. */
export function monitorSources(
  board: Board,
  datasets: Record<string, BoardTable>,
  t: TFunction,
): MonitorSource[] {
  const cards = new Map(board.cards.map((card) => [card.id, card]));
  return board.cards.flatMap((card, index) => {
    const source =
      card.type === "widget" && !card.recipe
        ? cards.get(card.smart?.sourceIds[0] ?? "")
        : card;
    if (!source || (!source.recipe && !source.metrics.length)) return [];
    const title = cardTitle(card, t("boards.page." + card.type));
    return [
      {
        id: card.id,
        title,
        label: `${index + 1}. ${title}`,
        metrics: source.metrics,
        recipe: source.recipe,
        table: datasets[source.id],
      },
    ];
  });
}

export function dimensionValues(
  table: BoardTable | undefined,
  dimension?: string,
) {
  if (!table || !dimension) return [];
  const index = table.columns.indexOf(dimension);
  const distinct = new Set<string>();
  for (const row of table.rows) {
    const value = row[index];
    if (value != null && String(value).trim()) distinct.add(String(value));
  }
  return Array.from(distinct, (value) => ({ value }));
}

export function defaultTerm(
  source: MonitorSource,
  left?: MonitorTerm,
): MonitorTerm {
  if (!source.recipe) {
    const field = left
      ? left.field.split(".")[0] + ".previous"
      : source.metrics[0];
    return { agg: "first", field };
  }
  const table = source.table;
  const field = table?.columns.find(
    (column, index) =>
      column !== left?.field &&
      table.rows.some((row) => {
        const cell = row[index];
        return (
          typeof cell === "number" ||
          (typeof cell === "string" && /^[+-]?[\d,.]+%?$/.test(cell.trim()))
        );
      }),
  );
  return field
    ? { field, agg: left?.agg === "count" ? "first" : left?.agg ?? "first" }
    : left
    ? { ...left }
    : { agg: "count", field: "" };
}

export function metricUnit(source: MonitorSource, field: string) {
  const index = source.metrics.findIndex((id) => id === field.split(".")[0]);
  return String(source.table?.rows[index]?.[3] ?? "");
}

export function initialMonitor(
  board: Board,
  source: MonitorSource,
): MonitorInput {
  const left = defaultTerm(source);
  return {
    boardId: board.id,
    boardName: board.name,
    cardId: source.id,
    cardTitle: source.title,
    metrics: source.metrics,
    recipe: source.recipe,
    name: "",
    unit: metricUnit(source, left.field),
    left,
    op: "value",
    comparison: "none",
    consecutive: 1,
    intervalMinutes: board.refreshMinutes || 15,
    enabled: true,
    notifyRecovery: true,
    deliveryMode: "immediate",
    severity: "normal",
  };
}

export function editMonitor(monitor: BoardMonitor): MonitorInput {
  const {
    boardId,
    boardName,
    cardId,
    cardTitle,
    recipe,
    metrics,
    name,
    unit,
    definition,
    left,
    op,
    right,
    filter,
    target,
    comparison,
    threshold,
    consecutive,
    intervalMinutes,
    enabled,
    notifyRecovery,
    deliveryMode,
    severity,
  } = monitor;
  return {
    boardId,
    boardName,
    cardId,
    cardTitle,
    recipe,
    metrics,
    name,
    unit,
    definition,
    left,
    op,
    right,
    filter,
    target,
    comparison,
    threshold,
    consecutive,
    intervalMinutes,
    enabled,
    notifyRecovery,
    deliveryMode: deliveryMode ?? "immediate",
    severity: severity ?? "normal",
  };
}

export function fieldLabel(field: string, t: TFunction) {
  const [metric, period] = field.split(".");
  return (
    metricLabel(metric as MetricId) +
    " · " +
    t("boards.page." + (period || "current"))
  );
}

export function formulaLabel(rule: MonitorInput, t: TFunction) {
  const term = ({ field, agg }: MonitorTerm) => {
    if (!rule.recipe) return fieldLabel(field, t);
    const calculation = t("boards.monitor." + agg);
    return agg === "count" ? calculation : `${calculation}(${field})`;
  };
  const left = term(rule.left);
  if (!rule.right || rule.op === "value") return left;
  const right = term(rule.right);
  if (rule.op === "change") return `(${left} − ${right}) ÷ |${right}| × 100%`;
  const sign = {
    add: "+",
    subtract: "−",
    multiply: "×",
    divide: "÷",
    percent: "÷",
  };
  return (
    `${left} ${sign[rule.op]} ${right}` +
    (rule.op === "percent" ? " × 100%" : "")
  );
}
