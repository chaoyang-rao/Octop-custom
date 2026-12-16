import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { boardTables } from "./smartData";
import { useBoardFilters } from "./useBoardFilters";
import BoardFilters from "./BoardFilters";
import BoardData from "./BoardData";
import DynamicData from "./DynamicData";
import type { Board, BoardCard, DynamicCard, SourceData } from "./types";

vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));
const live: DynamicCard = {
  recipe: "live",
  title: "By site",
  source: "production",
  scope: "December",
  tool: "daily_counts",
  type: "table",
  columns: ["日期", "基地", "品类", "数量"],
  rows: [
    ["2026-12-11", "深圳", "手机", 0],
    ["2026-12-12", "北京", "平板", 21],
    ["2026-12-12", "深圳", "手机", 4],
  ],
  fetched_at: "2026-12-14T00:00:00Z",
  truncated: false,
};
const weekly: SourceData = {
  source: "aftersales",
  status: "available",
  warnings: [],
  period: "current",
  comparison: "comparison",
  fetched_at: live.fetched_at,
  metrics: [
    { id: "c_rate", value: 21, previous: 0, unit: "%" },
    { id: "b_rate", value: 12, previous: 3, unit: "%" },
  ],
};
const dynamic = new Map([
  ["live", live],
  [
    "all",
    {
      ...live,
      recipe: "all",
      columns: ["date", "base", "category", "Count"],
      source: "another",
    },
  ],
  [
    "areas",
    {
      ...live,
      recipe: "areas",
      columns: ["仓库", "数量"],
      rows: [
        ["深圳", 2],
        ["北京", 1],
      ],
    },
  ],
  [
    "daily",
    {
      ...live,
      recipe: "daily",
      columns: ["date", "数量"],
      rows: [["2026-12-12", 25]],
    },
  ],
]);
const cards: BoardCard[] = [
  ...[...dynamic.keys()].map((recipe) => ({
    recipe,
    id: recipe,
    type: "table" as const,
    width: 2 as const,
    metrics: [],
  })),
  { id: "both", width: 1, type: "bar", metrics: ["b_rate", "c_rate"] },
  { id: "B", width: 1, type: "kpi", metrics: ["b_rate"] },
];
const board: Board = { id: "north", name: "Stats", cards, refreshMinutes: 0 };

it("uses exact dimension values across matching sources, distinguishes warehouse from site and changes no source rows", () => {
  const { result, rerender } = renderHook(
    (id) => useBoardFilters({ ...board, id }, [weekly], dynamic),
    { initialProps: "north" },
  );
  const point = {
    field: "数量",
    value: 0,
    row: { 日期: "2026-12-11", 基地: "深圳", 品类: "手机", 数量: 0 },
  };
  expect(result.current.canLink(point)).toBe(true);
  act(() => result.current.link(point));
  for (const recipe of ["live", "all"])
    expect(result.current.dynamic.get(recipe)).toMatchObject({
      rows: [live.rows[0]],
    });
  expect(result.current.dynamic.get("areas")).toBe(dynamic.get("areas"));
  expect(result.current.notes.areas).toBeDefined();
  expect(result.current.excluded.has("daily")).toBe(true);
  expect(result.current.dynamic.get("daily")).toMatchObject({ rows: [] });
  expect(live.rows.length).toBe(3);
  expect(result.current.cards.map((item) => item.id)).toEqual(
    cards.map((item) => item.id),
  );
  act(() => result.current.clear());
  act(() => result.current.link({ ...point, field: "基地", value: "深圳" }));
  expect(result.current.conditions).toEqual({ values: { base: "深圳" } });
  expect(result.current.dynamic.get("live")).toMatchObject({
    rows: [live.rows[0], live.rows[2]],
  });
  rerender("other");
  expect(result.current.summary).toBe("");
  rerender("north");
  expect(result.current.summary).toBe("");
});

it("filters comparable segments while leaving source comparisons intact", () => {
  const { result } = renderHook(() =>
    useBoardFilters(board, [weekly], dynamic),
  );
  act(() =>
    result.current.link({ field: "本期", value: 21, metric: "c_rate" }),
  );
  expect(
    result.current.cards.find((item) => item.id === "both")?.metrics,
  ).toEqual(["c_rate"]);
  expect(result.current.excluded.has("B")).toBe(true);
  expect(result.current.dynamic.get("live")).toBe(live);
  expect(result.current.notes.live).toBeDefined();
  expect(result.current.canLink({ field: "数量", value: 0 })).toBe(false);
});

it("provides an inclusive date range and clears it; skips undated aggregates", () => {
  function Example() {
    const filters = useBoardFilters(board, [weekly], dynamic);
    const query = filters.dynamic.get("live") as DynamicCard;
    return (
      <>
        <BoardFilters filters={filters} />
        <output>{query.rows.length}</output>
        <p>{filters.notes.both}</p>
      </>
    );
  }
  render(<Example />);
  fireEvent.change(screen.getByLabelText("boards.filters.start"), {
    target: { value: "2026-12-12" },
  });
  fireEvent.change(screen.getByLabelText("boards.filters.end"), {
    target: { value: "2026-12-12" },
  });
  expect(screen.getByRole("status")).toHaveTextContent("2");
  expect(screen.getByText("boards.filters.fixed")).toBeVisible();
  fireEvent.click(screen.getByText("boards.filters.clear"));
  expect(screen.getByRole("status")).toHaveTextContent("3");
});

it("does not link different events, invalid date columns or ambiguous groups", () => {
  const rows = {
    ...live,
    columns: ["date", "基地", "base", "状态", "单量"],
    rows: [["2026-02-30", "A", "B", "normal", 3]],
  };
  const { result } = renderHook(() =>
    useBoardFilters(board, [weekly], new Map([["live", rows]])),
  );
  expect(result.current.options.has("date")).toBe(false);
  expect(result.current.options.has("base")).toBe(false);
  expect(
    result.current.canLink({
      field: "状态",
      value: "normal",
      source: "checks",
    }),
  ).toBe(false);
  expect(
    result.current.canLink({
      field: "状态",
      value: "normal",
      source: "production",
    }),
  ).toBe(true);
  expect(
    result.current.canLink({ field: "维修日期", value: "2026-02-28" }),
  ).toBe(false);
});

it.each(["table", "kpi", "bar"] as const)(
  "attaches row, scope and zero-valued data in a dynamic %s",
  (type) => {
    const onPoint = vi.fn();
    render(
      <DynamicData
        data={live}
        type={type}
        timeZone="Asia/Shanghai"
        onExpanded={vi.fn()}
        onPoint={onPoint}
      />,
    );
    fireEvent.click(screen.getByText("0"));
    expect(onPoint).toHaveBeenCalledWith({
      field: "数量",
      value: 0,
      row: { 日期: "2026-12-11", 基地: "深圳", 品类: "手机", 数量: 0 },
      source: "production",
      scope: "December",
    });
  },
);

it("uses the correct category index for a transposed bar", () => {
  const onPoint = vi.fn();
  render(
    <DynamicData
      data={{ ...live, columns: ["正常", "停用", "异常"], rows: [[13, 0, 6]] }}
      type="bar"
      timeZone="Asia/Shanghai"
      onExpanded={vi.fn()}
      onPoint={onPoint}
    />,
  );
  fireEvent.click(screen.getByText("异常"));
  expect(onPoint.mock.calls[0][0]).toMatchObject({ field: "异常", value: 6 });
});

it("allows keyboard follow-up on the previous period with its original scope", () => {
  const onPoint = vi.fn();
  render(
    <BoardData
      card={{ id: "rate", width: 1, type: "kpi", metrics: ["c_rate"] }}
      data={[weekly]}
      loading={false}
      timeZone="Asia/Shanghai"
      onExpanded={vi.fn()}
      onPoint={onPoint}
    />,
  );
  fireEvent.keyDown(screen.getByRole("button", { name: /previous 0.00%/ }), {
    key: "Enter",
  });
  expect(onPoint.mock.calls[0][0]).toMatchObject({
    metric: "c_rate",
    value: 0,
    scope: "comparison",
    row: { "boards.page.period": "current", "boards.page.unit": "%" },
  });
});

it("selects the clicked line node without treating a missing value as zero", async () => {
  const read = HTMLElement.prototype.getBoundingClientRect;
  const bounds = vi
    .spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("recharts-responsive-container")
        ? new DOMRect(0, 0, 340, 150)
        : read.call(this);
    });
  try {
    const onPoint = vi.fn();
    const { container } = render(
      <DynamicData
        data={{
          ...live,
          columns: ["日期", "金额"],
          rows: [
            ["2026-12-11", 1],
            ["2026-12-12", null],
            ["2026-12-13", -9],
          ],
        }}
        type="line"
        timeZone="Asia/Shanghai"
        onExpanded={vi.fn()}
        onPoint={onPoint}
      />,
    );
    await waitFor(() =>
      expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(2),
    );
    fireEvent.click(container.querySelectorAll(".recharts-line-dot")[1]);
    expect(onPoint.mock.calls[0][0]).toMatchObject({
      field: "金额",
      value: -9,
      row: { 日期: "2026-12-13", 金额: -9 },
    });
  } finally {
    bounds.mockRestore();
  }
});

it("keeps the manual period on non-date links and restores the original selection after following a point", () => {
  const { result } = renderHook(() =>
    useBoardFilters(board, [weekly], dynamic),
  );
  const manual = {
    start: "2026-12-10",
    end: "2026-12-13",
    values: { base: "深圳" },
  };
  act(() => result.current.change(manual));
  act(() =>
    result.current.link({ field: "本期", value: 21, metric: "c_rate" }),
  );
  expect(result.current.conditions).toEqual({
    ...manual,
    values: { base: "深圳", segment: "C" },
  });
  expect(result.current.applied.both).toBe("boards.filters.segment C");
  expect(result.current.applied.daily).toBe("2026-12-10 – 2026-12-13");
  expect(result.current.applied.areas).toBeUndefined();
  act(() =>
    result.current.link({
      field: "数量",
      value: 0,
      row: { 日期: "2026-12-11", 基地: "深圳", 品类: "手机", 数量: 0 },
    }),
  );
  expect(result.current.conditions.start).toBe("2026-12-11");
  expect(result.current.conditions.end).toBe("2026-12-11");
  act(() => result.current.unlink?.());
  expect(result.current.conditions).toEqual(manual);
  expect(result.current.unlink).toBeUndefined();
});

it("supplies only visible cells to analysis and export and annotates partial coverage", () => {
  const { result } = renderHook(() =>
    useBoardFilters(board, [weekly], dynamic),
  );
  act(() =>
    result.current.link({
      field: "数量",
      value: 4,
      row: { 日期: "2026-12-12", 基地: "深圳", 品类: "手机", 数量: 4 },
    }),
  );
  const {
    cards: visible,
    data,
    dynamic: filtered,
    notes,
    excluded,
    applied,
  } = result.current;
  const tables = boardTables(visible, data, filtered, notes, excluded, applied);
  expect(tables.live.rows).toEqual([["2026-12-12", "深圳", "手机", 4]]);
  expect(tables.daily.scope).toContain("2026-12-12");
  expect(tables.daily.scope).not.toContain("深圳");
  expect(tables.daily.warnings).toContain(notes.daily);
  expect(tables.both.scope).not.toContain("2026-12-12");
  expect(JSON.stringify(tables)).not.toContain("sealed");
  act(() => result.current.clear());
  act(() =>
    result.current.link({ field: "质退率", metric: "c_rate", value: 21 }),
  );
  const selected = result.current;
  const scoped = boardTables(
    selected.cards,
    selected.data,
    selected.dynamic,
    selected.notes,
    selected.excluded,
    selected.applied,
  );
  expect(scoped.B).toBeUndefined();
  expect(scoped.both.rows.map((row) => row[1])).toEqual([21]);
});
