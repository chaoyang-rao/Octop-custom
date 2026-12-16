import type { BoardCard, BoardTable } from "./types";

export type LayoutPreset = "smart" | "compact" | "focus";
export type VisualSpan = 3 | 4 | 6 | 8 | 12;
export type ResizeAxis = "both" | "x" | "y";

type CardWidth = BoardCard["width"];

export const CARD_MIN_HEIGHT = 160;
export const CARD_MAX_HEIGHT = 960;

export function clampCardHeight(height: number): number {
  const snapped = Math.round(height / 8) * 8;
  return Math.max(CARD_MIN_HEIGHT, Math.min(CARD_MAX_HEIGHT, snapped));
}

export function snapCardWidth(
  startPxWidth: number,
  dx: number,
  gridPxWidth: number,
  initialWidth: CardWidth,
): CardWidth {
  if (gridPxWidth <= 0 || Math.abs(dx) < 20) return initialWidth;
  const ratio = (startPxWidth + dx) / gridPxWidth;
  if (ratio < 0.48) return 1;
  if (ratio < 0.8) return 2;
  return 3;
}

export function computeResizedSize(input: {
  axis: ResizeAxis;
  dx: number;
  dy: number;
  startPxWidth: number;
  startPxHeight: number;
  gridPxWidth: number;
  initialWidth: CardWidth;
  initialHeight?: number;
}): { width: CardWidth; height?: number } {
  const width =
    input.axis === "y"
      ? input.initialWidth
      : snapCardWidth(
          input.startPxWidth,
          input.dx,
          input.gridPxWidth,
          input.initialWidth,
        );
  const adjustHeight =
    input.axis === "y"
      ? Math.abs(input.dy) >= 6 || input.initialHeight != null
      : input.axis === "both" &&
        (Math.abs(input.dy) >= 12 || input.initialHeight != null);
  const height = adjustHeight
    ? clampCardHeight(input.startPxHeight + input.dy)
    : input.initialHeight;
  return { width, height };
}

const tierOrder: Record<BoardCard["type"], number> = {
  kpi: 0,
  action: 0,
  line: 1,
  bar: 1,
  widget: 1,
  analysis: 2,
  table: 2,
  note: 2,
};

function numericColumnCount(table?: BoardTable): number {
  if (!table || !table.rows.length) return 0;
  return table.columns.filter(
    (_, index) =>
      table.rows.some((row) => typeof row[index] === "number") &&
      table.rows.every(
        (row) => row[index] == null || typeof row[index] === "number",
      ),
  ).length;
}

function isWideTable(card: BoardCard, table?: BoardTable): boolean {
  if (table) {
    return table.columns.length >= 5 || table.rows.length >= 5;
  }
  if (card.recipe) return true;
  return card.metrics.length >= 4;
}

function isCompactType(card: BoardCard): boolean {
  return card.type === "kpi" || card.type === "action";
}

function preferredWidth(
  card: BoardCard,
  preset: LayoutPreset,
  table?: BoardTable,
): CardWidth {
  if (preset === "focus") {
    if (card.type === "kpi") {
      return table && (numericColumnCount(table) >= 3 || table.rows.length >= 3)
        ? 2
        : 1;
    }
    if (card.type === "action") return 1;
    return 3;
  }

  if (preset === "compact") {
    if (card.type === "table") {
      if (isWideTable(card, table)) return 3;
      return card.width === 1 ? 1 : 2;
    }
    if (card.type === "kpi" || card.type === "action") return 1;
    if (card.type === "note") {
      return (card.note?.length ?? 0) > 300 ? 2 : 1;
    }
    return card.width === 3 ? 2 : card.width;
  }

  // "smart": executive Bento hierarchy.
  switch (card.type) {
    case "kpi":
      return table && (numericColumnCount(table) >= 3 || table.rows.length >= 4)
        ? 2
        : 1;
    case "action":
      return 1;
    case "bar":
    case "line":
      if (
        table &&
        (table.rows.length >= 12 || numericColumnCount(table) >= 3)
      ) {
        return 3;
      }
      return 2;
    case "widget":
      if (card.smart?.code) return 3;
      if (
        card.smart?.spec?.layout === "grid" &&
        card.smart.spec.blocks.length >= 3
      ) {
        return 3;
      }
      if (
        card.smart?.spec?.blocks.length === 1 &&
        card.smart.spec.blocks[0].kind === "summary"
      ) {
        return 1;
      }
      return 2;
    case "analysis":
      return 2;
    case "table":
      return isWideTable(card, table) ? 3 : 1;
    case "note":
      return (card.note?.length ?? 0) > 240 ? 2 : 1;
  }
}

function withWidth(card: BoardCard, width: CardWidth): BoardCard {
  return card.width === width ? card : { ...card, width };
}

/**
 * Greedy first-fit row packer that stays as close as possible to the input
 * order while closing awkward right-side gaps.
 */
function packCompact(
  cards: readonly BoardCard[],
  datasets?: Record<string, BoardTable>,
): BoardCard[] {
  const remaining = cards.map((card) =>
    withWidth(card, preferredWidth(card, "compact", datasets?.[card.id])),
  );
  const result: BoardCard[] = [];

  while (remaining.length) {
    const first = remaining.shift()!;
    if (first.width === 3) {
      result.push(first);
      continue;
    }

    if (first.width === 2) {
      // Pair 2 + 1 cleanly when a 1-col card exists nearby, otherwise pair 2 + 2 for 50/50.
      const smallIndex = remaining.findIndex((item) => item.width === 1);
      if (smallIndex !== -1) {
        result.push(first, remaining.splice(smallIndex, 1)[0]);
        continue;
      }
      const medIndex = remaining.findIndex((item) => item.width === 2);
      if (medIndex !== -1) {
        result.push(first, remaining.splice(medIndex, 1)[0]);
        continue;
      }
      result.push(withWidth(first, 3));
      continue;
    }

    // first.width === 1
    let used = 1;
    const row: BoardCard[] = [first];
    while (used < 3) {
      const need = 3 - used;
      const exact = remaining.findIndex((item) => item.width === need);
      if (exact !== -1) {
        row.push(remaining.splice(exact, 1)[0]);
        used += need;
        break;
      }
      if (need === 2) {
        const one = remaining.findIndex((item) => item.width === 1);
        if (one !== -1) {
          row.push(remaining.splice(one, 1)[0]);
          used += 1;
          continue;
        }
      }
      break;
    }
    if (row.length === 1 && !isCompactType(row[0])) {
      result.push(withWidth(row[0], 3));
    } else {
      result.push(...row);
    }
  }

  return result;
}

/**
 * Executive Bento auto-layout:
 *   Tier 0 (top): KPIs & quick actions
 *   Tier 1 (middle): Charts & interactive widgets
 *   Tier 2 (bottom): AI analysis, tables & notes
 * Avoids stranded cards and fills visual rows cleanly.
 */
function packSmart(
  cards: readonly BoardCard[],
  datasets?: Record<string, BoardTable>,
): BoardCard[] {
  const sized = cards.map((card, index) => ({
    card: withWidth(card, preferredWidth(card, "smart", datasets?.[card.id])),
    tier: tierOrder[card.type],
    index,
  }));

  const tier0 = sized
    .filter((entry) => entry.tier === 0)
    .sort((a, b) => a.index - b.index)
    .map((entry) => entry.card);
  const tier1 = sized
    .filter((entry) => entry.tier === 1)
    .sort((a, b) => a.index - b.index)
    .map((entry) => entry.card);
  const tier2 = sized
    .filter((entry) => entry.tier === 2)
    .sort((a, b) => a.index - b.index)
    .map((entry) => entry.card);

  const result: BoardCard[] = [];

  // Pull small/medium items from Tier 0 cleanly.
  const t0Small = tier0.filter((card) => card.width === 1);
  const t0Wide = tier0.filter((card) => card.width >= 2);

  // Separate Tier 1 into medium (w=2), small (w=1), and full (w=3).
  const t1Small = tier1.filter((card) => card.width === 1);
  const t1Med = tier1.filter((card) => card.width === 2);
  const t1Full = tier1.filter((card) => card.width === 3);

  // Separate Tier 2 into small (w=1), medium (w=2), and full (w=3).
  const t2Small = tier2.filter((card) => card.width === 1);
  const t2Med = tier2.filter((card) => card.width === 2);
  const t2Full = tier2.filter((card) => card.width === 3);

  // 1. Place top summary strip (Tier 0 small cards).
  if (t0Small.length === 1 && !t0Wide.length && t1Med.length) {
    // Pair a solitary top KPI with the first chart/widget for a crisp 1 + 2 row.
    result.push(t0Small.shift()!, t1Med.shift()!);
  } else if (t0Small.length === 1 && !t0Wide.length && t2Med.length) {
    result.push(t0Small.shift()!, t2Med.shift()!);
  } else {
    result.push(...t0Small);
  }

  // Place wide KPIs (e.g. multi-metric dynamic KPIs).
  while (t0Wide.length) {
    const first = t0Wide.shift()!;
    if (first.width === 3) {
      result.push(first);
    } else if (t0Wide.length && t0Wide[0].width === 2) {
      result.push(first, t0Wide.shift()!);
    } else if (t1Small.length) {
      result.push(first, t1Small.shift()!);
    } else {
      result.push(withWidth(first, 3));
    }
  }

  // 2. Place visual charts & widgets (Tier 1).
  // Pair odd w=2 chart with a compact card (t1Small, or compact t2Small like a summary table)
  // so 2+1 rows stay cohesive (matching the classic overview layout).
  while (t1Med.length) {
    if (t1Med.length >= 2 && (t1Med.length !== 1 || !t1Small.length)) {
      // Keep even pairs together as 50/50 when there's no compact partner waiting for a 2+1 row.
      if (t1Med.length % 2 === 1 && t1Small.length) {
        result.push(t1Med.shift()!, t1Small.shift()!);
      } else {
        result.push(t1Med.shift()!, t1Med.shift()!);
      }
      continue;
    }
    const lone = t1Med.shift()!;
    if (t1Small.length) {
      result.push(lone, t1Small.shift()!);
    } else if (t2Small.length) {
      result.push(lone, t2Small.shift()!);
    } else {
      result.push(withWidth(lone, 3));
    }
  }

  // Remaining Tier 1 small widgets.
  if (t1Small.length === 1) {
    if (t2Med.length) {
      result.push(t1Small.shift()!, t2Med.shift()!);
    } else if (t2Small.length) {
      result.push(t1Small.shift()!, t2Small.shift()!);
    } else {
      result.push(withWidth(t1Small.shift()!, 3));
    }
  } else {
    result.push(...t1Small);
  }

  // Full-width Tier 1 charts/widgets.
  result.push(...t1Full);

  // 3. Place analysis, tables & notes (Tier 2).
  while (t2Med.length) {
    if (t2Med.length >= 2 && (t2Med.length % 2 === 0 || !t2Small.length)) {
      result.push(t2Med.shift()!, t2Med.shift()!);
    } else if (t2Small.length) {
      result.push(t2Med.shift()!, t2Small.shift()!);
    } else {
      result.push(withWidth(t2Med.shift()!, 3));
    }
  }

  result.push(...t2Full);

  if (t2Small.length === 1) {
    result.push(withWidth(t2Small[0], 3));
  } else {
    result.push(...t2Small);
  }

  return result;
}

function packFocus(
  cards: readonly BoardCard[],
  datasets?: Record<string, BoardTable>,
): BoardCard[] {
  const ordered = cards
    .map((card, index) => ({
      card: withWidth(card, preferredWidth(card, "focus", datasets?.[card.id])),
      tier: tierOrder[card.type],
      index,
    }))
    .sort((a, b) => a.tier - b.tier || a.index - b.index)
    .map((entry) => entry.card);

  // If there is only a single top KPI/action followed by full-width items, give it full width too.
  const topSmall = ordered.filter((card) => card.width === 1);
  if (topSmall.length === 1 && ordered.length > 1) {
    return ordered.map((card) =>
      card.id === topSmall[0].id ? withWidth(card, 3) : card,
    );
  }
  return ordered;
}

export function autoLayoutCards(
  cards: readonly BoardCard[],
  preset: LayoutPreset = "smart",
  datasets?: Record<string, BoardTable>,
): BoardCard[] {
  if (cards.length <= 1) {
    return cards.map((card) =>
      cards.length === 1 && !isCompactType(card) ? withWidth(card, 3) : card,
    );
  }
  if (preset === "compact") return packCompact(cards, datasets);
  if (preset === "focus") return packFocus(cards, datasets);
  return packSmart(cards, datasets);
}

export function sameCardLayout(
  a: readonly BoardCard[],
  b: readonly BoardCard[],
): boolean {
  return (
    a.length === b.length &&
    a.every(
      (card, index) => card.id === b[index].id && card.width === b[index].width,
    )
  );
}

/**
 * Maps cards to 12-column desktop spans.
 * - When `balance` is false (e.g. layout edit mode) or on a 1-card board,
 *   cards keep their exact explicit spans: 1 -> 4, 2 -> 8, 3 -> 12.
 * - When `balance` is true on multi-card boards, incomplete rows are evenly
 *   balanced (e.g. 2-up 50/50, 4-up compact KPI strips, side-by-side 2+2 charts,
 *   full-width lone medium card) so boards never show awkward dead gaps.
 */
export function resolveVisualSpans(
  cards: readonly BoardCard[],
  balance: boolean,
): VisualSpan[] {
  const raw = (width: CardWidth): VisualSpan =>
    width === 3 ? 12 : width === 2 ? 8 : 4;

  if (!balance || cards.length <= 1) {
    return cards.map((card) => raw(card.width));
  }

  const spans: VisualSpan[] = [];
  let i = 0;

  while (i < cards.length) {
    const current = cards[i];

    if (current.width === 3) {
      spans.push(12);
      i += 1;
      continue;
    }

    if (current.width === 2) {
      const next = cards[i + 1];
      const afterNext = cards[i + 2];
      const afterTwo = cards[i + 3];
      if (next?.width === 1) {
        spans.push(8, 4);
        i += 2;
      } else if (
        next?.width === 2 &&
        (afterNext?.width !== 1 || afterTwo?.width === 1)
      ) {
        spans.push(6, 6);
        i += 2;
      } else {
        spans.push(12);
        i += 1;
      }
      continue;
    }

    // current.width === 1: inspect contiguous run of width-1 cards.
    let run = 1;
    while (i + run < cards.length && cards[i + run].width === 1) {
      run += 1;
    }
    const after = cards[i + run];

    if (run === 1) {
      if (after?.width === 2) {
        spans.push(4, 8);
        i += 2;
      } else {
        spans.push(4);
        i += 1;
      }
      continue;
    }

    if (run === 2) {
      spans.push(6, 6);
      i += 2;
      continue;
    }

    if (run === 3) {
      spans.push(4, 4, 4);
      i += 3;
      continue;
    }

    // run >= 4
    const fourCompact = cards
      .slice(i, i + 4)
      .every((card) => isCompactType(card));
    const preferFour =
      fourCompact &&
      (run === 4 ||
        run === 7 ||
        run === 8 ||
        (run === 5 && after?.width === 2));

    if (preferFour) {
      spans.push(3, 3, 3, 3);
      i += 4;
    } else if (!fourCompact && run === 4) {
      spans.push(6, 6);
      i += 2;
    } else {
      spans.push(4, 4, 4);
      i += 3;
    }
  }

  return spans;
}
