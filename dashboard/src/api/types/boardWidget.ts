/** Display instructions only. Live values come from the selected BoardTable. */
export type WidgetColor =
  | "brand"
  | "blue"
  | "green"
  | "teal"
  | "orange"
  | "red"
  | "violet";
export type WidgetBlock = {
  kind: "summary" | "flow" | "rank" | "meter" | "signal";
  value: string;
  label?: string | null;
  color: WidgetColor;
  aggregate: "none" | "sum" | "min" | "max" | "count";
  order: "source" | "asc" | "desc";
  target?: number | null;
  highlight?: {
    op: "gt" | "gte" | "lt" | "lte" | "eq";
    value: number;
    color: WidgetColor;
  } | null;
};
export type WidgetSpec = {
  title: string;
  layout: "stack" | "grid";
  blocks: WidgetBlock[];
};
