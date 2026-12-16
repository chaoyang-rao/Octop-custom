import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { BoardTable } from "../../api/types/boards";
import type { WidgetBlock, WidgetSpec } from "../../api/types/boardWidget";
import GeneratedWidget from "./GeneratedWidget";

const table: BoardTable = {
  id: "source",
  title: "生产积压",
  source: "生产 MCP",
  scope: "当前快照",
  fetchedAt: "2026-12-01T00:00:00Z",
  warnings: [],
  columns: ["阶段", "积压量", "变化量"],
  rows: [
    ["待初检", 35, -8],
    ["待维修", 201, 0],
    ["待复检", null, 9],
  ],
};
const flow: WidgetBlock = {
  kind: "flow",
  label: "阶段",
  value: "积压量",
  order: "source",
  aggregate: "none",
  color: "blue",
  highlight: { op: "gt", value: 200, color: "red" },
};
const rank: WidgetBlock = {
  kind: "rank",
  label: "阶段",
  value: "变化量",
  order: "desc",
  aggregate: "none",
  color: "teal",
};
const spec: WidgetSpec = {
  title: "生产积压",
  layout: "grid",
  blocks: [flow, rank],
};

it("combines a flow and reversible ranking and forwards the original clicked row", () => {
  const onPoint = vi.fn();
  render(<GeneratedWidget spec={spec} table={table} onPoint={onPoint} />);
  const stages = within(screen.getByRole("region", { name: "积压量" }));
  const queue = within(screen.getByRole("region", { name: "变化量" }));
  expect(stages.getByText("201").closest("button")).toHaveAttribute(
    "data-color",
    "red",
  );
  expect(stages.getByText("35").closest("button")).not.toHaveAttribute(
    "data-color",
  );
  expect(stages.getByText("—")).toBeVisible();
  expect(queue.getByText("0")).toBeVisible();
  expect(queue.getAllByRole("button")[1]).toHaveTextContent("待复检");
  fireEvent.click(queue.getByText("boards.widget.desc"));
  expect(queue.getAllByRole("button")[1]).toHaveTextContent("待初检");
  fireEvent.click(queue.getByText("-8"));
  expect(onPoint).toHaveBeenCalledWith({
    field: "变化量",
    value: -8,
    row: { 阶段: "待初检", 积压量: 35, 变化量: -8 },
    source: table.source,
    scope: table.scope,
  });
});

it("updates with live filters, shows no invented zero for null groups, and fails closed on missing fields", () => {
  const widget = {
    ...spec,
    blocks: [{ ...flow, kind: "summary" as const, aggregate: "sum" as const }],
  };
  const { rerender } = render(
    <GeneratedWidget
      spec={widget}
      table={{ ...table, rows: [...table.rows, ["待初检", 15, 7]] }}
    />,
  );
  expect(screen.getByText("50")).toBeVisible();
  expect(screen.getByText("—")).toBeVisible();
  rerender(<GeneratedWidget spec={widget} table={table} />);
  expect(screen.queryByText("50")).toBeNull();
  expect(screen.getByText("35")).toBeVisible();
  rerender(
    <GeneratedWidget
      spec={widget}
      table={{ ...table, columns: ["阶段", "其他", "变化量"] }}
    />,
  );
  expect(screen.getByText("boards.widget.incompatible")).toBeVisible();
  expect(screen.queryByText("35")).toBeNull();
});

it("preserves access to all rows in later pages", () => {
  const widget = {
    ...spec,
    blocks: [{ ...flow, kind: "meter" as const, target: 100 }],
  };
  render(
    <GeneratedWidget
      spec={widget}
      table={{
        ...table,
        rows: Array.from({ length: 123 }, (_, i) => [
          "阶段" + (i + 1),
          i + 1,
          i,
        ]),
      }}
    />,
  );
  expect(screen.queryByText("阶段123")).toBeNull();
  const field = screen.getByRole("textbox");
  fireEvent.change(field, { target: { value: "13" } });
  fireEvent.keyUp(field, {
    key: "Enter",
    keyCode: 13,
    target: { value: "13" },
  });
  expect(screen.getByText("阶段123")).toBeVisible();
});

it("displays the original units but prevents a single scale for quantities and rates", () => {
  const mixed: BoardTable = {
    ...table,
    columns: ["指标", "本期", "单位"],
    rows: [
      ["销量", 123, "%"],
      ["金额", 234, "元"],
    ],
  };
  const block: WidgetBlock = {
    ...flow,
    kind: "summary",
    label: "指标",
    value: "本期",
    highlight: null,
  };
  const { rerender } = render(
    <GeneratedWidget spec={{ ...spec, blocks: [block] }} table={mixed} />,
  );
  expect(screen.getByText("123%")).toBeVisible();
  expect(screen.getByText("234元")).toBeVisible();
  rerender(
    <GeneratedWidget
      spec={{ ...spec, blocks: [{ ...block, kind: "rank" }] }}
      table={mixed}
    />,
  );
  expect(screen.getByText("boards.widget.incompatible")).toBeVisible();
});
