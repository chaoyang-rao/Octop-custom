import type { DynamicCard, MetricId } from "./boards";

export type SharingMode = "local" | "enterprise";

export type TemplateCard = {
  type: DynamicCard["type"];
  width: 1 | 2 | 3;
  metrics: MetricId[];
  title?: string;
  recipe?: string;
};

export type TemplateScope = {
  audience: "all" | "selected";
  member_ids: string[];
};

export type BoardTemplate = TemplateScope & {
  id: string;
  name: string;
  mine: boolean;
  owner: string;
  revision: number;
  updated_at: number;
  card_count: number;
  sources: string[];
};

export type TemplateLibrary = {
  mode: SharingMode | "unsupported" | "unavailable";
  members: { id: string; name: string }[];
  templates: BoardTemplate[];
};

type Layout = {
  cards: TemplateCard[];
  refreshMinutes: number;
};

export type ShareInput = Layout & TemplateScope & { name: string };

export type TemplateCopy = Layout & {
  template: BoardTemplate;
  missing_sources: string[];
};
