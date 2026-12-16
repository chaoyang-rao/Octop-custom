import { describe, it, expect, vi } from "vitest";
import { previewBoard } from "../../api/modules/boards";
import {
  cardsFor,
  cloneBoard,
  parseMetrics,
  planBoard,
  quickBoard,
} from "./model";

vi.mock("../../api/modules/boards", () => ({ previewBoard: vi.fn() }));

describe("board plans", () => {
  it("distinguishes segments, rates and counts in a chat turn", () => {
    expect(parseMetrics("B、C 端质退率，维修成功率")).toEqual([
      "b_rate",
      "c_rate",
      "repair_rate",
    ]);
    expect(parseMetrics("B端销量、C端质退量")).toEqual([
      "b_sales",
      "c_returns",
    ]);
    expect(parseMetrics("C 端质退率和负利润单量")).toEqual([
      "c_rate",
      "negative_count",
    ]);
    expect(parseMetrics("After-sales return rate")).toEqual([
      "b_rate",
      "c_rate",
    ]);
    expect(parseMetrics("总销售额和增长百分比")).toEqual([]);
  });

  it("keeps different sources in separate comparisons and removes duplicates", () => {
    const cards = cardsFor(
      ["b_rate", "repair_rate", "c_rate", "repair_rate"],
      "bar",
    );
    expect(cards.map((c) => c.metrics)).toEqual([
      ["b_rate", "c_rate"],
      ["repair_rate"],
    ]);
  });

  it("stores layout and opaque recipes only, without tool results", async () => {
    vi.mocked(previewBoard).mockResolvedValueOnce({
      name: "点检",
      refreshMinutes: -1,
      warnings: [],
      cards: [
        {
          title: "状态分布",
          type: "bar",
          recipe: "opaque-id",
          source: "inspection",
          tool: "dj_overview",
          scope: "today",
          columns: ["状态", "设备数"],
          rows: [["在用", 234]],
          truncated: false,
          fetched_at: "2026-11-23T00:00:00.000Z",
        },
      ],
    });
    const draft = await planBoard("统计点检设备数量");
    expect(draft.previews[0].rows).toEqual([["在用", 234]]);
    expect(draft.refreshMinutes).toBe(15);
    expect(draft.cards[0]).toEqual({
      id: expect.any(String),
      title: "状态分布",
      metrics: [],
      type: "bar",
      recipe: "opaque-id",
      width: 2,
    });
  });

  it("doesn't silently replace missing results with common metrics", async () => {
    vi.mocked(previewBoard).mockResolvedValueOnce({
      name: "",
      cards: [],
      refreshMinutes: 0,
      warnings: ["无权"],
    });
    const result = await planBoard("按基地统计销量");
    expect(result.cards).toHaveLength(0);
    expect(result.warnings).toEqual(["无权"]);
  });

  it("matches common metrics only on explicit fallback", () => {
    const result = quickBoard("用表格展示负利润单量，每30分钟刷新");
    expect(result).toMatchObject({
      previews: [],
      refreshMinutes: 30,
      cards: [{ type: "table", metrics: ["negative_count"] }],
    });
  });

  it("clones a board with fresh IDs, remapped smart refs, preserved theme, and stripped subscription", () => {
    const source = {
      id: "board-1",
      name: "Daily Ops",
      refreshMinutes: 15,
      theme: "editorial" as const,
      subscription: { mode: "local" as const, id: "tpl-1", revision: 2 },
      cards: [
        {
          id: "c1",
          title: "Orders",
          type: "table" as const,
          metrics: [],
          recipe: "r1",
          width: 3 as const,
        },
        {
          id: "c2",
          title: "AI Summary",
          type: "analysis" as const,
          metrics: [],
          width: 2 as const,
          smart: { sourceIds: ["c1"], prompt: "Summarize", auto: true },
        },
        {
          id: "c3",
          title: "Go to Orders",
          type: "action" as const,
          metrics: [],
          width: 1 as const,
          smart: {
            sourceIds: [],
            prompt: "",
            action: "jump" as const,
            targetId: "c1",
          },
        },
      ],
    };
    const copy1 = cloneBoard(source, [source.name], "Copy");
    expect(copy1.id).not.toBe(source.id);
    expect(copy1.name).toBe("Daily Ops (Copy)");
    expect(copy1.theme).toBe("editorial");
    expect(copy1.refreshMinutes).toBe(15);
    expect(copy1.subscription).toBeUndefined();
    expect(copy1.cards.map((c) => c.id)).not.toEqual(["c1", "c2", "c3"]);
    const newC1 = copy1.cards[0].id;
    expect(copy1.cards[1].smart?.sourceIds).toEqual([newC1]);
    expect(copy1.cards[2].smart?.targetId).toBe(newC1);

    const copy2 = cloneBoard(source, [source.name, copy1.name], "Copy");
    expect(copy2.name).toBe("Daily Ops (Copy 2)");
  });
});
