import type {
  SharingMode,
  TemplateCard,
  TemplateCopy,
} from "../../api/types/boardShares";
import { newId } from "./model";
import {
  metricSources,
  refreshOptions,
  type Board,
  type BoardCard,
  type BoardState,
} from "./types";

// Use the same allowlist both ways. No saved rows, automation, script, note,
// alert or local IDs can cross the sharing boundary with a card.
export function templateCards(
  cards: (BoardCard | TemplateCard)[],
): TemplateCard[] {
  return cards.flatMap(({ type, width, title, recipe, metrics }) => {
    if (
      !(
        type === "kpi" ||
        type === "bar" ||
        type === "line" ||
        type === "table"
      ) ||
      ![1, 2, 3].includes(width) ||
      !Array.isArray(metrics) ||
      !metrics.every(
        (id) =>
          typeof id === "string" &&
          Object.prototype.hasOwnProperty.call(metricSources, id),
      ) ||
      (metrics.length ? !!recipe : typeof recipe !== "string" || !recipe)
    )
      return [];
    const card: TemplateCard = { type, width, metrics };
    if (typeof title === "string" && title.trim()) card.title = title.trim();
    if (recipe) card.recipe = recipe;
    return [card];
  });
}

export function unsubscribe(board: Board): Board {
  const copy = { ...board };
  delete copy.subscription;
  return copy;
}

export function installTemplate(
  state: BoardState,
  mode: SharingMode,
  copy: TemplateCopy,
  subscribe: boolean,
): BoardState | null {
  const { template, refreshMinutes } = copy;
  const cards = templateCards(copy.cards);
  if (
    !cards.length ||
    cards.length !== copy.cards.length ||
    !refreshOptions.includes(refreshMinutes) ||
    !template.name.trim()
  )
    return null;

  // Sync installs a new board. Edits, bindings and alerts stay on the old board.
  const boards = state.boards.map((board) =>
    subscribe &&
    board.subscription?.mode === mode &&
    board.subscription.id === template.id
      ? unsubscribe(board)
      : board,
  );
  const name = template.name.trim().slice(0, 60);
  const board: Board = {
    id: newId(),
    cards: cards.map((card) => ({ ...card, id: newId() })),
    refreshMinutes,
    name,
  };
  let suffix = 2;
  while (boards.some((item) => item.name === board.name)) {
    board.name = name.slice(0, 52) + " (" + suffix++ + ")";
  }
  if (subscribe) {
    board.subscription = { mode, id: template.id, revision: template.revision };
  }
  return { activeId: board.id, boards: [...boards, board] };
}
