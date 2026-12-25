import type { MetricId } from "./boards";

export type MonitorTerm = {
  field: string;
  agg: "first" | "last" | "sum" | "avg" | "max" | "min" | "count";
};
export type MonitorInput = {
  boardId: string;
  boardName: string;
  cardId: string;
  cardTitle: string;
  recipe?: string;
  metrics: MetricId[];
  name: string;
  unit: string;
  definition?: string;
  left: MonitorTerm;
  op:
    | "value"
    | "add"
    | "subtract"
    | "multiply"
    | "divide"
    | "percent"
    | "change";
  right?: MonitorTerm;
  filter?: { field: string; value: string };
  target?: number;
  comparison: "gt" | "gte" | "lt" | "lte" | "none";
  threshold?: number;
  consecutive: number;
  intervalMinutes: number;
  enabled: boolean;
  notifyRecovery: boolean;
  deliveryMode?: "immediate" | "summary";
  severity?: "normal" | "urgent";
};
export type MonitorEvent = {
  id: string;
  kind: "alert" | "recovery";
  message: string;
  channel: "feishu" | "app";
  at: string;
  read: boolean;
  value?: number | null;
  threshold?: number | null;
  comparison?: "gt" | "gte" | "lt" | "lte" | null;
  unit?: string;
  delivered?: boolean;
};
export type DeliverySettings = {
  quietStart: string | null;
  quietEnd: string | null;
};
export type BoardMonitor = MonitorInput & {
  id: string;
  value: number | null;
  status: "pending" | "normal" | "warning" | "alert" | "unavailable";
  streak: number;
  checkedAt: string | null;
  error: string;
  events: MonitorEvent[];
};

export type MonitorChatInput = {
  boardId: string;
  boardName: string;
  cards: {
    id: string;
    title: string;
    position: number;
    metrics: MetricId[];
    recipe?: string;
  }[];
  prompt: string;
  history: string[];
  focusId?: string;
  monitorId?: string;
  draft?: MonitorInput;
};

export type MonitorProposal = {
  question?: string;
  input?: MonitorInput;
  previous?: MonitorInput;
  monitorId?: string;
  reading?: { value?: number | null; error: string };
};
