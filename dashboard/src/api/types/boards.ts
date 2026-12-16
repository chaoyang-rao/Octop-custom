export const metricSources = {
  b_rate: "aftersales",
  c_rate: "aftersales",
  b_sales: "aftersales",
  c_sales: "aftersales",
  b_returns: "aftersales",
  c_returns: "aftersales",
  pass_rate: "production",
  repair_count: "production",
  repair_rate: "production",
  internal_time: "production",
  total_time: "production",
  negative_count: "negative_profit",
  total_profit: "negative_profit",
  avg_profit: "negative_profit",
} as const;
export type MetricId = keyof typeof metricSources;
export type SourceId = (typeof metricSources)[MetricId];
export type Metric = {
  id: MetricId;
  value: number | null;
  previous: number | null;
  unit: string;
};
export type SourceData = {
  source: SourceId;
  status: "available" | "unavailable" | "partial";
  period: string;
  comparison: string;
  fetched_at: string | null;
  warnings: string[];
  metrics: Metric[];
};

/** The source result is ephemeral. Only recipe and presentation settings may be saved. */
export type DynamicCard = {
  recipe: string;
  title: string;
  source: string;
  tool: string;
  scope: string;
  type: "kpi" | "bar" | "line" | "table";
  columns: string[];
  rows: (string | number | null)[][];
  truncated: boolean;
  fetched_at: string;
};

export type BoardPlan = {
  name: string;
  refreshMinutes: number;
  cards: DynamicCard[];
  warnings: string[];
};

export type BoardEditInput = {
  name: string;
  refreshMinutes: number;
  cards: {
    id: string;
    title: string;
    type:
      | "kpi"
      | "bar"
      | "line"
      | "table"
      | "note"
      | "analysis"
      | "action"
      | "widget";
    width: 1 | 2 | 3;
    metrics: string[];
    recipe?: string;
  }[];
  prompt: string;
  focusId?: string;
  history: string[];
};

export type BoardEdit = {
  name?: string;
  refreshMinutes?: number;
  question?: string;
  updates: {
    id: string;
    title?: string;
    type?: "kpi" | "bar" | "line" | "table";
    width?: 1 | 2 | 3;
    position?: number;
    remove?: boolean;
    data?: DynamicCard;
  }[];
};

export type BoardCell = string | number | null;
export type BoardTable = {
  id: string;
  title: string;
  source: string;
  scope: string;
  columns: string[];
  rows: BoardCell[][];
  fetchedAt: string;
  warnings: string[];
};
export type BoardPoint = {
  field: string;
  value: BoardCell;
  row?: Record<string, BoardCell>;
  source?: string;
  scope?: string;
  metric?: MetricId;
};
