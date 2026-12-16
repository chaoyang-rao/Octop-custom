import { afterEach, expect, it, vi } from "vitest";
import { boardMonitorsApi as api } from "../../api/modules/boardMonitors";
import type { BoardMonitor } from "../../api/types/boardMonitors";
import type { BoardState } from "./types";
import { pauseRemoved } from "./useBoardMonitors";

const original: BoardState = {
  activeId: "a",
  boards: [
    {
      id: "a",
      name: "Operations",
      refreshMinutes: 5,
      cards: [
        {
          id: "data",
          type: "table",
          metrics: [],
          recipe: "original",
          width: 1,
        },
        {
          id: "widget",
          type: "widget",
          metrics: [],
          width: 1,
          smart: { sourceIds: ["data"], prompt: "chart" },
        },
      ],
    },
  ],
};

afterEach(() => vi.restoreAllMocks());

it("keeps checks running after layout changes", async () => {
  const list = vi.spyOn(api, "list");
  const next = structuredClone(original);
  next.boards[0].cards.reverse();
  next.boards[0].cards[0].width = 3;
  expect(await pauseRemoved(original, next)).toBe(0);
  expect(list).not.toHaveBeenCalled();
});

it("pauses only old personal bindings after a query replacement, including linked widgets", async () => {
  const rule = {
    id: "m1",
    boardId: "a",
    cardId: "data",
    enabled: true,
    metrics: [],
    recipe: "original",
  } as BoardMonitor;
  vi.spyOn(api, "list").mockResolvedValue([
    rule,
    { ...rule, id: "m2", cardId: "widget" },
    { ...rule, id: "m3", boardId: "elsewhere" },
    { ...rule, id: "m4", recipe: "new" },
    { ...rule, id: "m5", enabled: false },
  ]);
  const toggle = vi.spyOn(api, "toggle").mockResolvedValue(rule);
  const next = structuredClone(original);
  next.boards[0].cards[0].recipe = "new";
  expect(await pauseRemoved(original, next)).toBe(2);
  expect(toggle.mock.calls).toEqual([
    ["m1", false],
    ["m2", false],
  ]);
});
