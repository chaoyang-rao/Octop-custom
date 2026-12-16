import type { MetricId } from "../../api/types/boards";
export {
  metricSources,
  type DynamicCard,
  type MetricId,
  type SourceData,
  type SourceId,
  type Metric,
} from "../../api/types/boards";
export const refreshOptions = [0, 5, 15, 30, 60];
export const boardThemes = [
  "bento",
  "editorial",
  "pop",
  "terminal",
  "minimal",
] as const;
export type BoardTheme = (typeof boardThemes)[number];
export type BoardCard = {
  id: string;
  title?: string;
  metrics: MetricId[];
  type:
    | "kpi"
    | "bar"
    | "line"
    | "table"
    | "note"
    | "analysis"
    | "action"
    | "widget";
  smart?: SmartConfig;
  width: 1 | 2 | 3;
  height?: number;
  note?: string;
  recipe?: string;
};
export type Board = {
  id: string;
  name: string;
  cards: BoardCard[];
  theme?: BoardTheme;
  subscription?: { mode: "enterprise" | "local"; id: string; revision: number };
  page?: { code: string; prompt: string };
  refreshMinutes: number;
};
export type BoardState = { boards: Board[]; activeId: string };

export type { BoardTable, BoardPoint, BoardCell } from "../../api/types/boards";
export type SmartConfig = {
  sourceIds: string[];
  prompt: string;
  auto?: boolean;
  action?: "report" | "csv" | "refresh" | "jump" | "expert" | "automation";
  agentId?: string;
  skill?: string;
  cronId?: string;
  targetId?: string;
  code?: string;
  spec?: import("../../api/types/boardWidget").WidgetSpec;
};
