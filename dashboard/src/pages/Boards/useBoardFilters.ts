import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import type {
  Board,
  BoardCell,
  BoardPoint,
  DynamicCard,
  SourceData,
} from "./types";

const labels = "boards.filters.";

// Do not equate similar measures, dates of different events, or sites with warehouses.
// Only unambiguous business dimensions can be shared between independent queries.
const aliases = {
  date: ["日期", "业务日期", "统计日期", "date", "day", "businessdate"],
  segment: ["业务端", "端别", "端类型", "endtype", "segment"],
  base: ["基地", "基地名称", "site", "base"],
  warehouse: ["仓库", "仓库名称", "仓库名", "warehouse", "warehousename"],
  category: ["品类", "品类名称", "类目", "category", "productcategoryname"],
  brand: ["品牌", "品牌名称", "brand"],
  model: ["机型", "型号", "model"],
  channel: ["渠道", "渠道名称", "channel"],
  supplier: ["供应商", "供应商名称", "supplier"],
  area: ["区域", "地区", "region"],
};
const names = new Map(
  Object.entries(aliases).flatMap(([key, fields]) =>
    fields.map((field) => [field, key] as const),
  ),
);
const localNames = new Set([
  "工序",
  "环节",
  "阶段",
  "状态",
  "分类",
  "项目",
  "stage",
  "status",
  "project",
]);

function dimension(column: string, source?: string) {
  const key = column.trim().toLowerCase().replace(/[ _]/g, "");
  if (source && localNames.has(key)) return source + " · " + column;
  return names.get(key);
}
function valueOf(key: string, cell: BoardCell) {
  if (cell == null || cell === "") return;
  const value = String(cell).trim();
  if (key === "date") {
    if (!/^\d{4}-\d\d-\d\d$/.test(value)) return;
    const parsed = new Date(value);
    return Number.isFinite(parsed.valueOf()) &&
      parsed.toISOString().startsWith(value)
      ? value
      : undefined;
  }
  if (key === "segment")
    return /^([bc])\s*端?$/i.exec(value)?.[1].toUpperCase();
  return value || undefined;
}

type Conditions = {
  start?: string;
  end?: string;
  values: Record<string, string>;
};
const empty: Conditions = { values: {} };
function segment(metric: string) {
  return /^([bc])_/.exec(metric)?.[1].toUpperCase();
}

function dimensions(columns: string[], source?: string) {
  const keys = columns.map((column) => dimension(column, source));
  const result = new Map<string, number>();
  keys.forEach((key, index) => {
    if (key && keys.indexOf(key) === keys.lastIndexOf(key))
      result.set(key, index);
  });
  return result;
}

function catalog(board: Board, dynamic: Map<string, DynamicCard | string>) {
  const fields = new Map<string, Map<string, number>>();
  const options = new Map<string, Set<string>>();
  function add(key: string, value: string) {
    if (!options.has(key)) options.set(key, new Set());
    options.get(key)!.add(value);
  }
  for (const card of board.cards) {
    for (const metric of card.metrics) {
      const end = segment(metric);
      if (end) add("segment", end);
    }
    if (!card.recipe || fields.has(card.recipe)) continue;
    const query = dynamic.get(card.recipe);
    if (!query || typeof query === "string") continue;
    const cols = dimensions(query.columns, query.source);
    fields.set(card.recipe, cols);
    for (const [key, i] of cols) {
      // An ambiguous or aggregate period column must not silently lose rows.
      const values = query.rows.map((row) => valueOf(key, row[i]));
      if (
        values.some(
          (v, j) => v === undefined && rowHasValue(query.rows[j][i]),
        ) ||
        !values.some(Boolean)
      ) {
        cols.delete(key);
        continue;
      }
      for (const v of values) if (v) add(key, v);
    }
  }
  return { fields, options };
}
function rowHasValue(cell: BoardCell) {
  return cell != null && cell !== "";
}

function pointConditions(point: BoardPoint, options: Map<string, Set<string>>) {
  const values: Record<string, string> = {};
  const part = point.metric && segment(point.metric);
  if (part && options.get("segment")?.has(part)) values.segment = part;
  if (point.metric) return values;
  const row = point.row ?? { [point.field]: point.value };
  for (const [key, i] of dimensions(Object.keys(row), point.source)) {
    const value = valueOf(key, Object.values(row)[i]);
    if (value && options.get(key)?.has(value)) values[key] = value;
  }
  const clicked = dimension(point.field, point.source);
  if (clicked && values[clicked]) return { [clicked]: values[clicked] };
  return values;
}

export function useBoardFilters(
  board: Board,
  data: SourceData[],
  dynamic: Map<string, DynamicCard | string>,
) {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const scope = JSON.stringify([user?.id, user?.username, board.id]);
  const [selection, setSelection] = useState<{
    scope: string;
    conditions: Conditions;
    original?: Conditions;
  }>({ scope, conditions: empty });
  if (selection.scope !== scope) setSelection({ scope, conditions: empty });
  const conditions = selection.scope === scope ? selection.conditions : empty;
  function change(next: Conditions) {
    setSelection({ scope, conditions: next });
  }

  const { fields, options } = useMemo(
    () => catalog(board, dynamic),
    [board, dynamic],
  );
  const label = (key: string) =>
    Object.prototype.hasOwnProperty.call(aliases, key) ? t(labels + key) : key;
  const { start, end, values } = conditions;
  const keys = Object.keys(values);
  if (start || end) keys.unshift("date");
  function description(key: string) {
    if (key === "date")
      return start === end
        ? String(start)
        : [start || "…", end || "…"].join(" – ");
    return label(key) + " " + values[key];
  }
  const applied: Record<string, string> = {};
  const notes: Record<string, string> = {};
  const excluded = new Set<string>();
  const filtered = new Map(dynamic);
  const cards = keys.length
    ? board.cards.map((card) => {
        const query = card.recipe && dynamic.get(card.recipe);
        const fixed = card.metrics.length > 0;
        if (!fixed && (!query || typeof query === "string")) return card;
        const cols = fields.get(card.recipe ?? "");
        const applies = (key: string) =>
          fixed
            ? key === "segment" && card.metrics.every((id) => segment(id))
            : cols?.has(key);
        const skipped = keys.filter((key) => !applies(key));
        if (skipped.length)
          notes[card.id] =
            fixed && skipped.length === 1 && skipped[0] === "date"
              ? t(labels + "fixed")
              : t(labels + "partial", {
                  fields: skipped.map(label).join(" / "),
                });
        if (skipped.length === keys.length) return card;
        applied[card.id] = keys.filter(applies).map(description).join(" · ");
        if (fixed) {
          const metrics = card.metrics.filter(
            (id) => segment(id) === values.segment,
          );
          if (metrics.length) return { ...card, metrics };
          excluded.add(card.id);
          notes[card.id] = t(labels + "excluded");
          return { ...card, metrics: [] };
        }
        if (query && typeof query !== "string" && cols && card.recipe) {
          const rows = query.rows.filter((row) =>
            keys.every((key) => {
              const index = cols.get(key);
              if (index == null) return true;
              const value = valueOf(key, row[index]);
              return key === "date"
                ? !!value &&
                    (!start || value >= start) &&
                    (!end || value <= end)
                : value === values[key];
            }),
          );
          filtered.set(card.recipe, { ...query, rows });
          if (!rows.length) {
            excluded.add(card.id);
            notes[card.id] = t(labels + "excluded");
          }
        }
        return card;
      })
    : board.cards;
  function link(point: BoardPoint) {
    const { date, ...rest } = pointConditions(point, options);
    setSelection({
      scope,
      original: selection.original ?? conditions,
      conditions: {
        ...conditions,
        ...(date ? { start: date, end: date } : {}),
        values: { ...values, ...rest },
      },
    });
  }
  return {
    cards,
    data,
    dynamic: keys.length ? filtered : dynamic,
    notes,
    excluded,
    applied,
    summary: keys.map(description).join(" · "),
    unlink: selection.original
      ? () => change(selection.original ?? empty)
      : undefined,
    conditions,
    options,
    label,
    change,
    clear: () => change(empty),
    link,
    canLink: (point: BoardPoint) =>
      Object.keys(pointConditions(point, options)).length > 0,
  };
}

// Keep chart bars, table values and SVG dots operable with the same keyboard controls.
export function pointHandlers(action: (() => void) | undefined, name: string) {
  if (!action) return {};
  return {
    "data-board-point": "",
    role: "button",
    tabIndex: 0,
    "aria-label": name,
    onClick: action,
    onKeyDown: (event: React.KeyboardEvent) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        event.stopPropagation();
        action();
      }
    },
  };
}
