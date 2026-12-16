import i18n from "../../i18n";
import { metricLabel, newId } from "./model";
import type { Board, BoardCard, BoardTable } from "./types";

export type PageDraft = {
  name: string;
  code: string;
  prompt: string;
  refreshMinutes: number;
  cards: BoardCard[];
};

export function pageTables(
  cards: BoardCard[],
  datasets: Record<string, BoardTable>,
): Record<string, BoardTable> {
  // Aliases are positional, never compacted on a filter miss, slow read or revoked grant.
  return Object.fromEntries(
    cards.map((card, index) => [
      `t${index + 1}`,
      datasets[card.id] ?? {
        id: card.id,
        title: card.title || card.metrics.map(metricLabel).join(" / "),
        source: "",
        scope: "",
        columns: [],
        rows: [],
        fetchedAt: "",
        warnings: [i18n.t("boards.studio.noRows")],
      },
    ]),
  );
}

// A page owns independent bindings. Do not copy source widgets, actions,
// notes, preview rows, or references to another board's local card IDs.
export function makePage(draft: PageDraft, id = newId()): Board {
  return {
    id,
    name: draft.name.trim(),
    refreshMinutes: draft.refreshMinutes,
    page: { code: draft.code, prompt: draft.prompt },
    cards: draft.cards.map((card, i) => ({
      id: `t${i + 1}`,
      title: card.title || card.metrics.map(metricLabel).join(" / "),
      type: "table",
      width: 3,
      metrics: [...card.metrics],
      ...(card.recipe ? { recipe: card.recipe } : {}),
    })),
  };
}
