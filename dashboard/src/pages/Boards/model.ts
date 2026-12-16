import { App } from "antd";
import { useMemo, useSyncExternalStore } from "react";
import { pauseRemoved } from "./useBoardMonitors";
import { previewBoard } from "../../api/modules/boards";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { generateId } from "../../utils/messageParser";
import i18n from "../../i18n";
import {
  boardThemes,
  metricSources,
  refreshOptions,
  type Board,
  type DynamicCard,
  type BoardCard,
  type BoardState,
  type MetricId,
  type SourceId,
} from "./types";

export const newId = generateId;

export function cloneBoard(
  board: Board,
  existingNames: string[],
  copySuffix: string,
): Board {
  const idMap = new Map(board.cards.map((card) => [card.id, newId()]));
  const cards: BoardCard[] = board.cards.map((card) => {
    const next: BoardCard = {
      ...card,
      id: idMap.get(card.id)!,
      metrics: [...card.metrics],
    };
    if (card.smart) {
      next.smart = {
        ...card.smart,
        sourceIds: card.smart.sourceIds.map((id) => idMap.get(id) ?? id),
        ...(card.smart.targetId
          ? { targetId: idMap.get(card.smart.targetId) ?? card.smart.targetId }
          : {}),
        ...(card.smart.spec
          ? {
              spec: {
                ...card.smart.spec,
                blocks: card.smart.spec.blocks.map((block) => ({
                  ...block,
                  ...(block.highlight
                    ? { highlight: { ...block.highlight } }
                    : {}),
                })),
              },
            }
          : {}),
      };
    }
    return next;
  });
  const base = board.name.trim().slice(0, 48);
  const label = copySuffix.trim() || "Copy";
  let name = `${base} (${label})`.slice(0, 60);
  let n = 2;
  while (existingNames.includes(name)) {
    name = `${base.slice(0, 44)} (${label} ${n++})`.slice(0, 60);
  }
  const copy: Board = {
    id: newId(),
    name,
    cards,
    refreshMinutes: board.refreshMinutes,
  };
  if (board.theme) copy.theme = board.theme;
  if (board.page) copy.page = { ...board.page };
  return copy;
}

export const metricLabel = (id: MetricId) => i18n.t(`boards.metrics.${id}`);
export const sourceLabel = (id: SourceId) => i18n.t(`boards.sources.${id}`);

function isMetric(value: unknown): value is MetricId {
  return (
    typeof value === "string" &&
    Object.prototype.hasOwnProperty.call(metricSources, value)
  );
}

type DataView = DynamicCard["type"];

export function cardsFor(ids: MetricId[], type: DataView = "kpi"): BoardCard[] {
  const groups = new Map<string, MetricId[]>();
  for (const id of new Set(ids)) {
    const key = type === "kpi" ? id : metricSources[id];
    const group = groups.get(key) ?? [];
    group.push(id);
    groups.set(key, group);
  }
  return Array.from(groups.values(), (metrics) => ({
    id: newId(),
    type,
    metrics,
    width: type === "kpi" ? 1 : 2,
  }));
}

function initialState(): BoardState {
  const overview = {
    id: "overview",
    name: i18n.t("boards.overview"),
    refreshMinutes: 15,
    cards: [
      ...cardsFor(["c_rate", "repair_rate", "negative_count"]),
      ...cardsFor(["b_rate", "c_rate"], "bar"),
      ...cardsFor(
        ["negative_count", "total_profit", "avg_profit"],
        "table",
      ).map((card) => ({ ...card, width: 1 as const })),
      ...cardsFor(
        ["b_sales", "c_sales", "b_returns", "c_returns"],
        "table",
      ).map((card) => ({ ...card, width: 3 as const })),
    ].map((card, index) => ({ ...card, id: `overview-${index + 1}` })),
  };
  return { boards: [overview], activeId: overview.id };
}

function validSmartCard(card: BoardCard) {
  if (!["analysis", "action", "widget"].includes(card.type)) return !card.smart;
  const config = card.smart;
  if (
    !config ||
    typeof config.prompt !== "string" ||
    !Array.isArray(config.sourceIds) ||
    !config.sourceIds.every((id) => typeof id === "string")
  )
    return false;
  if (card.type === "widget")
    return config.code !== undefined
      ? typeof config.code === "string" &&
          !!config.code.trim() &&
          config.code.length <= 65536 &&
          !config.spec
      : Array.isArray(config.spec?.blocks) && config.spec.blocks.length > 0;
  if (card.type === "action")
    return [
      "csv",
      "report",
      "refresh",
      "jump",
      "expert",
      "automation",
    ].includes(config.action ?? "");
  return true;
}

function readBoards(raw: string | null): BoardState {
  if (raw) {
    try {
      const value: BoardState = JSON.parse(raw);
      if (
        value.boards.some((board) => board.id === value.activeId) &&
        value.boards.every(
          (board) =>
            typeof board.name === "string" &&
            refreshOptions.includes(board.refreshMinutes) &&
            (board.theme === undefined || boardThemes.includes(board.theme)) &&
            (board.page === undefined ||
              (typeof board.page?.code === "string" &&
                board.page.code.length > 0 &&
                board.page.code.length <= 65536 &&
                typeof board.page.prompt === "string")) &&
            Array.isArray(board.cards) &&
            board.cards.every(
              (card) =>
                [
                  "kpi",
                  "bar",
                  "line",
                  "table",
                  "note",
                  "analysis",
                  "action",
                  "widget",
                ].includes(card.type) &&
                validSmartCard(card) &&
                (card.height === undefined ||
                  (typeof card.height === "number" &&
                    Number.isFinite(card.height) &&
                    card.height >= 140 &&
                    card.height <= 960)) &&
                Array.isArray(card.metrics) &&
                card.metrics.every(isMetric) &&
                (card.recipe === undefined ||
                  (typeof card.recipe === "string" &&
                    card.recipe.length > 0 &&
                    card.type !== "note" &&
                    card.metrics.length === 0)),
            ),
        )
      )
        return value;
    } catch {
      /* Invalid local configuration can be replaced with a fresh board. */
    }
  }
  return initialState();
}

const changed = "octop:boards-changed";
function subscribe(listener: () => void) {
  window.addEventListener(changed, listener);
  window.addEventListener("storage", listener);
  return () => {
    window.removeEventListener(changed, listener);
    window.removeEventListener("storage", listener);
  };
}

// Only layouts and explicitly saved notes belong in storage. Fetch current metrics on display.
export function useBoards(): [BoardState, (next: BoardState) => boolean] {
  const user = useCurrentUser();
  const { message } = App.useApp();
  const key = user ? `octop:boards:v1:${user.id}:${user.username}` : null;
  const raw = useSyncExternalStore(subscribe, () =>
    key ? localStorage.getItem(key) : null,
  );
  const state = useMemo(() => readBoards(raw), [raw]);
  function save(next: BoardState) {
    if (!key) return false;
    try {
      if (localStorage.getItem(key) !== raw) {
        message.warning(i18n.t("boards.edit.conflict"));
        return false;
      }
      localStorage.setItem(key, JSON.stringify(next));
    } catch {
      message.error(i18n.t("boards.saveError"));
      return false;
    }
    void pauseRemoved(state, next)
      .then((count) => {
        if (count)
          message.info(i18n.t("boards.monitor.sourcePaused", { count }));
      })
      .catch(() => message.warning(i18n.t("boards.monitor.pauseFailed")));
    window.dispatchEvent(new Event(changed));
    return true;
  }
  return [state, save];
}

const production: [MetricId, RegExp][] = [
  ["pass_rate", /通过率|直通率|pass rate/i],
  ["repair_rate", /维修成功率|修复率|repair success/i],
  ["repair_count", /维修完成|维修量|completed repairs/i],
  ["internal_time", /内部时效|internal (lead )?time/i],
  ["total_time", /整体时效|总时效|overall (lead )?time/i],
];

export function parseMetrics(text: string): MetricId[] {
  const ids = new Set<MetricId>();
  for (const part of text.split(
    /[。；;\n]|(?<=[率量数])[，,、和与](?=\s*[bc]\s*端)/i,
  )) {
    const ends: ("b" | "c")[] = [];
    if (/b\s*(?:端|侧|[、/和与,，&+ ]\s*c)|\bb\b/i.test(part)) ends.push("b");
    if (/c\s*(?:端|侧|[、/和与,，&+ ]\s*b)|\bc\b/i.test(part)) ends.push("c");
    if (!ends.length) ends.push("b", "c");
    const sales = /销量|销售量|\bsales\b/i.test(
      part.replace(/after[- ]?sales/gi, ""),
    );
    const returns = /质退(量|数|单量|台数)|quality returns\b/i.test(part);
    const rate = /质退率|质量退货率|return rate/i.test(part);
    for (const end of ends) {
      if (rate || (!sales && !returns && /质退|售后|after.?sales/i.test(part)))
        ids.add(`${end}_rate`);
      if (sales) ids.add(`${end}_sales`);
      if (returns) ids.add(`${end}_returns`);
    }
    if (/负利润|亏损|negative profit/i.test(part)) {
      const total = /总额|合计|金额|总利润|总亏损|total profit/i.test(part);
      const avg = /单均|平均|均值|avg|average/i.test(part);
      if (total) ids.add("total_profit");
      if (avg) ids.add("avg_profit");
      if ((!total && !avg) || /单量|订单数|单数|count/i.test(part))
        ids.add("negative_count");
    }
  }
  for (const [id, re] of production) if (re.test(text)) ids.add(id);
  if (
    /生产|production/i.test(text) &&
    !production.some(([, re]) => re.test(text))
  ) {
    ids.add("pass_rate");
    ids.add("repair_rate");
    ids.add("repair_count");
  }
  return [...ids];
}

export type Proposal = {
  name: string;
  cards: BoardCard[];
  previews: DynamicCard[];
  warnings: string[];
  refreshMinutes: number;
};

export async function planBoard(
  text: string,
  signal?: AbortSignal,
): Promise<Proposal> {
  const plan = await previewBoard(text, signal);
  const previews = plan.cards.filter(
    (card) =>
      card.recipe && ["kpi", "bar", "line", "table"].includes(card.type),
  );
  return {
    name: plan.name.trim().slice(0, 60) || text.slice(0, 24),
    refreshMinutes: refreshOptions.includes(plan.refreshMinutes)
      ? plan.refreshMinutes
      : 15,
    warnings: plan.warnings,
    previews,
    cards: previews.map((card) => ({
      id: newId(),
      recipe: card.recipe,
      metrics: [],
      title: card.title.slice(0, 60),
      type: card.type,
      width:
        card.type === "kpi"
          ? 1
          : card.type === "bar" || card.type === "line"
          ? 2
          : 3,
    })),
  };
}

// Explicitly requested offline fallback. Never infer custom dimensions or time ranges here.
export function quickBoard(text: string): Proposal {
  const fallbackName = text.trim().slice(0, 24);
  const type = /表格|明细表|table/i.test(text)
    ? "table"
    : /柱|对比|bar chart/i.test(text)
    ? "bar"
    : "kpi";
  const refresh = text.match(/(?:^|\D)(5|15|30|60)\s*(?:分钟|min)/i);
  return {
    name: fallbackName,
    cards: cardsFor(parseMetrics(text), type),
    refreshMinutes: /手动|manual/i.test(text)
      ? 0
      : refresh
      ? Number(refresh[1])
      : 15,
    warnings: [],
    previews: [],
  };
}
