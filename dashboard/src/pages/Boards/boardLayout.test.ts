import { describe, expect, it } from "vitest";
import {
  autoLayoutCards,
  clampCardHeight,
  computeResizedSize,
  resolveVisualSpans,
  sameCardLayout,
  snapCardWidth,
} from "./boardLayout";
import type { BoardCard, BoardTable } from "./types";

function card(
  id: string,
  type: BoardCard["type"],
  width: BoardCard["width"] = 1,
  extra: Partial<BoardCard> = {},
): BoardCard {
  return { id, type, width, metrics: [], ...extra };
}

function tableData(
  id: string,
  cols: number,
  rows: number,
  numericCols = 1,
): BoardTable {
  const columns = Array.from({ length: cols }, (_, i) => `c${i}`);
  const body = Array.from({ length: rows }, (_, r) =>
    columns.map((_, c) => (c >= cols - numericCols ? r + 1 : `dim-${r}`)),
  );
  return {
    id,
    title: id,
    source: "mcp",
    scope: "7d",
    columns,
    rows: body,
    fetchedAt: "2026-12-15T00:00:00Z",
    warnings: [],
  };
}

function rowSums(spans: number[]): number[] {
  const rows: number[] = [];
  let sum = 0;
  for (const span of spans) {
    if (sum + span > 12) {
      rows.push(sum);
      sum = 0;
    }
    sum += span;
  }
  if (sum) rows.push(sum);
  return rows;
}

describe("boardLayout", () => {
  it("groups KPIs on top, charts in middle, and tables below in smart mode without holes", () => {
    const messy = [
      card("tbl", "table", 3, { recipe: "r1" }),
      card("k1", "kpi", 1),
      card("bar", "bar", 2),
      card("note", "note", 1, { note: "Short note" }),
      card("k2", "kpi", 1),
      card("line", "line", 2),
    ];

    const laid = autoLayoutCards(messy, "smart");
    expect(laid.map((c) => c.id)).toEqual([
      "k1",
      "k2",
      "bar",
      "line",
      "tbl",
      "note",
    ]);
    expect(laid.map((c) => c.width)).toEqual([1, 1, 2, 2, 3, 3]);
    expect(resolveVisualSpans(laid, true)).toEqual([6, 6, 6, 6, 12, 12]);
    expect(rowSums(resolveVisualSpans(laid, true))).toEqual([12, 12, 12, 12]);
  });

  it("preserves the classic overview structure (3 KPIs, bar + compact table, full table)", () => {
    const overview = [
      card("k1", "kpi", 1, { metrics: ["c_rate"] }),
      card("k2", "kpi", 1, { metrics: ["repair_rate"] }),
      card("k3", "kpi", 1, { metrics: ["negative_count"] }),
      card("bar", "bar", 2, { metrics: ["b_rate", "c_rate"] }),
      card("t1", "table", 1, {
        metrics: ["negative_count", "total_profit", "avg_profit"],
      }),
      card("t2", "table", 3, {
        metrics: ["b_sales", "c_sales", "b_returns", "c_returns"],
      }),
    ];

    const laid = autoLayoutCards(overview, "smart");
    expect(sameCardLayout(overview, laid)).toBe(true);
    expect(resolveVisualSpans(laid, true)).toEqual([4, 4, 4, 8, 4, 12]);
  });

  it("uses live dataset density to widen dense charts and multi-column tables", () => {
    const cards = [
      card("k1", "kpi", 1),
      card("k2", "kpi", 1),
      card("line", "line", 2),
      card("tbl", "table", 1),
    ];
    const datasets = {
      line: tableData("line", 2, 14, 1),
      tbl: tableData("tbl", 5, 3, 3),
    };

    const laid = autoLayoutCards(cards, "smart", datasets);
    expect(laid.map((c) => [c.id, c.width])).toEqual([
      ["k1", 1],
      ["k2", 1],
      ["line", 3],
      ["tbl", 3],
    ]);
  });

  it("packs gaps tightly in compact mode while staying close to original order", () => {
    const cards = [
      card("t1", "table", 3, { recipe: "r1" }),
      card("k1", "kpi", 1),
      card("b1", "bar", 2),
      card("k2", "kpi", 1),
      card("t2", "table", 3, { recipe: "r2" }),
      card("k3", "kpi", 1),
      card("n1", "note", 1, { note: "Memo" }),
    ];

    const laid = autoLayoutCards(cards, "compact");
    expect(laid.map((c) => c.id)).toEqual([
      "t1",
      "k1",
      "b1",
      "k2",
      "k3",
      "n1",
      "t2",
    ]);
    expect(rowSums(resolveVisualSpans(laid, true))).toEqual([12, 12, 12, 12]);
  });

  it("expands charts and tables to full width in focus mode", () => {
    const cards = [
      card("b1", "bar", 2),
      card("k1", "kpi", 1),
      card("k2", "kpi", 1),
      card("t1", "table", 2),
    ];

    const laid = autoLayoutCards(cards, "focus");
    expect(laid.map((c) => [c.id, c.width])).toEqual([
      ["k1", 1],
      ["k2", 1],
      ["b1", 3],
      ["t1", 3],
    ]);
    expect(resolveVisualSpans(laid, true)).toEqual([6, 6, 12, 12]);
  });

  it("balances 4-up KPI strips and 50/50 chart rows in view mode, but keeps raw widths in edit mode", () => {
    const cards = [
      card("k1", "kpi", 1),
      card("k2", "kpi", 1),
      card("k3", "kpi", 1),
      card("k4", "kpi", 1),
      card("b1", "bar", 2),
      card("l1", "line", 2),
    ];

    expect(resolveVisualSpans(cards, true)).toEqual([3, 3, 3, 3, 6, 6]);
    expect(resolveVisualSpans(cards, false)).toEqual([4, 4, 4, 4, 8, 8]);
  });

  it("does not strand a single width-1 card when balancing consecutive width-2 cards", () => {
    const cards = [
      card("b1", "bar", 2),
      card("l1", "line", 2),
      card("t1", "table", 1),
    ];
    expect(resolveVisualSpans(cards, true)).toEqual([12, 8, 4]);
    expect(rowSums(resolveVisualSpans(cards, true))).toEqual([12, 12]);
  });

  it("respects explicit width on a single-card board", () => {
    expect(resolveVisualSpans([card("k1", "kpi", 1)], true)).toEqual([4]);
    expect(resolveVisualSpans([card("b1", "bar", 2)], true)).toEqual([8]);
    expect(resolveVisualSpans([card("t1", "table", 3)], true)).toEqual([12]);
  });

  it.each(["smart", "compact", "focus"] as const)(
    "is idempotent for preset %s",
    (preset) => {
      const sample = [
        card("t1", "table", 3, { recipe: "r1" }),
        card("k1", "kpi", 1),
        card("b1", "bar", 2),
        card("k2", "kpi", 1),
        card("l1", "line", 2),
        card("n1", "note", 1, { note: "Short" }),
      ];
      const once = autoLayoutCards(sample, preset);
      const twice = autoLayoutCards(once, preset);
      expect(sameCardLayout(once, twice)).toBe(true);
    },
  );

  it("clamps and snaps dragged card width and height cleanly across axes", () => {
    expect(clampCardHeight(80)).toBe(160);
    expect(clampCardHeight(1400)).toBe(960);
    expect(clampCardHeight(303)).toBe(304);

    // Deadzone keeps initial width on small jitter
    expect(snapCardWidth(300, 10, 900, 1)).toBe(1);
    expect(snapCardWidth(300, 260, 900, 1)).toBe(2);
    expect(snapCardWidth(300, 500, 900, 1)).toBe(3);

    // Horizontal edge only resizes width, preserves height
    expect(
      computeResizedSize({
        axis: "x",
        dx: 300,
        dy: 120,
        startPxWidth: 300,
        startPxHeight: 240,
        gridPxWidth: 900,
        initialWidth: 1,
        initialHeight: undefined,
      }),
    ).toEqual({ width: 2, height: undefined });

    // Vertical edge only resizes height, preserves width
    expect(
      computeResizedSize({
        axis: "y",
        dx: 500,
        dy: 100,
        startPxWidth: 300,
        startPxHeight: 240,
        gridPxWidth: 900,
        initialWidth: 1,
        initialHeight: undefined,
      }),
    ).toEqual({ width: 1, height: 344 });

    // Corner resizes both width and height
    expect(
      computeResizedSize({
        axis: "both",
        dx: 480,
        dy: 160,
        startPxWidth: 300,
        startPxHeight: 240,
        gridPxWidth: 900,
        initialWidth: 1,
        initialHeight: undefined,
      }),
    ).toEqual({ width: 3, height: 400 });
  });
});
