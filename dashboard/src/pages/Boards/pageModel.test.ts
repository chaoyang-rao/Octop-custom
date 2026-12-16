import { describe, it, expect, vi } from "vitest";
import { generatePageCode } from "../../api/modules/boards";
import { request } from "../../api/request";
import { makePage, pageTables } from "./pageModel";
import type { BoardCard, BoardTable } from "./types";

vi.mock("../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));

const first: BoardCard = {
  id: "source1",
  title: "Daily",
  type: "line",
  width: 1,
  metrics: [],
  recipe: "sealed-secret",
};
const second: BoardCard = {
  id: "other",
  title: "After-sales",
  type: "kpi",
  width: 1,
  metrics: ["c_rate"],
};
const input: BoardTable = {
  id: "source1",
  title: "Daily",
  source: "private",
  scope: "sensitive",
  columns: ["day", "sales"],
  rows: [["secret-day", 12345]],
  fetchedAt: "2026-12-01",
  warnings: [],
};
describe("whole dashboard data contract", () => {
  it("keeps bound tables in their original positions even when an earlier source becomes unavailable", () => {
    const subset = pageTables([first, second], {
      other: { ...input, id: "other" },
    });
    expect(subset.t1.rows).toEqual([]);
    expect(subset.t2.id).toBe("other");
    expect(Object.keys(subset)).toEqual(["t1", "t2"]);
  });
  it("stores only a fresh binding copy, never a preview row or source widget", () => {
    const original: BoardCard = {
      ...first,
      type: "widget",
      smart: {
        sourceIds: ["x"],
        code: "Widget script",
        prompt: "private prompt",
      },
    };
    const page = makePage(
      {
        name: "Test",
        prompt: "create",
        code: "function render(){return 'ok'}",
        refreshMinutes: 15,
        cards: [original, second],
      },
      "page",
    );
    expect(page.cards[0]).toEqual({
      title: "Daily",
      type: "table",
      width: 3,
      id: "t1",
      recipe: first.recipe,
      metrics: [],
    });
    expect(page.cards[1].id).toBe("t2");
    expect(page.cards[1].metrics).toEqual(second.metrics);
    expect(page.cards[1].metrics).not.toBe(second.metrics);
    expect(original.type).toBe("widget");
    expect(page.page?.prompt).toBe("create");
    expect(JSON.stringify(page)).not.toContain("private prompt");
  });
  it("generates one page from field names without row data, scope or encrypted recipes", async () => {
    const sources = pageTables([first, second], {
      source1: input,
      other: { ...input, id: "other", title: "Production" },
    });
    await generatePageCode("generate", sources, new AbortController().signal);
    const [path, options] = vi.mocked(request).mock.calls[0];
    expect(path).toBe("/boards/page-code");
    expect(JSON.parse(String(options?.body))).toEqual({
      prompt: "generate",
      tables: [
        {
          key: "t1",
          title: "Daily",
          columns: ["day", "sales"],
          numeric: ["sales"],
        },
        {
          key: "t2",
          title: "Production",
          columns: ["day", "sales"],
          numeric: ["sales"],
        },
      ],
    });
  });
});
