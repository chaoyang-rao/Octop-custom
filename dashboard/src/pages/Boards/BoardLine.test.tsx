import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, it, expect, vi } from "vitest";
import DynamicData from "./DynamicData";
import BoardData from "./BoardData";
import type { DynamicCard } from "./types";

vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));
beforeEach(() => {
  const read = HTMLElement.prototype.getBoundingClientRect;
  const bounds = vi
    .spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("recharts-responsive-container")
        ? new DOMRect(0, 0, 340, 150)
        : read.call(this);
    });
  return () => void bounds.mockRestore();
});

const result: DynamicCard = {
  title: "每日负利润",
  recipe: "abc",
  type: "line",
  scope: "一周",
  source: "负利润",
  tool: "trend",
  truncated: false,
  fetched_at: "2026-12-08T00:00:00Z",
  columns: ["日期", "单均亏损"],
  rows: [
    ["2026-12-01", -30],
    ["2026-12-02", 0],
    ["2026-12-03", null],
    ["2026-12-04", 8],
    ["2026-12-05", 4],
  ],
};
it("plots dates in order with a gap at a null value, retaining zero and negative observations", async () => {
  const { container } = render(
    <DynamicData
      data={result}
      type="line"
      timeZone="Asia/Shanghai"
      onExpanded={vi.fn()}
    />,
  );
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(4),
  );
  const path = container
    .querySelector(".recharts-line-curve")
    ?.getAttribute("d");
  expect(path?.match(/M/g)).toHaveLength(2);
  expect(path).not.toContain("NaN");
  expect(container.querySelector("svg")).toHaveTextContent("12-01");
  expect(container.querySelector("svg")).toHaveTextContent("12-05");
});
it("keeps the last observation visible when paging a line", async () => {
  const { container } = render(
    <DynamicData
      data={{
        ...result,
        rows: Array.from({ length: 11 }, (_, i) => ["组" + i, i]),
      }}
      type="line"
      timeZone="UTC"
      onExpanded={vi.fn()}
    />,
  );
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(10),
  );
  const input = screen
    .getByLabelText("boards.dynamic.pages")
    .querySelector("input")!;
  fireEvent.keyUp(input, { key: "Enter", keyCode: 13, target: { value: "2" } });
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(1),
  );
  expect(container.querySelector("svg")).toHaveTextContent("组10");
});
it("renders a fixed comparison chronologically and retains the source", async () => {
  const { container } = render(
    <BoardData
      loading={false}
      timeZone="UTC"
      onExpanded={vi.fn()}
      card={{ id: "card", width: 2, type: "line", metrics: ["c_rate"] }}
      data={[
        {
          source: "aftersales",
          status: "available",
          period: "current",
          comparison: "prior",
          fetched_at: "2026-12-08T00:00:00Z",
          warnings: [],
          metrics: [{ id: "c_rate", unit: "%", previous: 0, value: 2 }],
        },
      ]}
    />,
  );
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(2),
  );
  const [a, b] = container.querySelectorAll(".recharts-line-dot");
  expect(Number(a.getAttribute("cx"))).toBeLessThan(
    Number(b.getAttribute("cx")),
  );
  expect(Number(a.getAttribute("cy"))).toBeGreaterThan(
    Number(b.getAttribute("cy")),
  );
  expect(screen.getByText("current")).toBeInTheDocument();
});
it("falls back to a readable table when the source is text-only", () => {
  render(
    <DynamicData
      data={{ ...result, rows: [["2026-12-01", "待核对"]] }}
      type="line"
      timeZone="UTC"
      onExpanded={vi.fn()}
    />,
  );
  expect(screen.getByText("boards.dynamic.fallback")).toBeInTheDocument();
  expect(screen.getByRole("table")).toHaveTextContent("待核对");
});

it("drops stale interactive dots when a linked filter narrows a trend to one date", async () => {
  const click = vi.fn();
  const line = (data: DynamicCard) => (
    <DynamicData
      data={data}
      type="line"
      timeZone="UTC"
      onPoint={click}
      onExpanded={vi.fn()}
    />
  );
  const { container, rerender } = render(line(result));
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(4),
  );
  rerender(line({ ...result, rows: [result.rows[3]] }));
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(1),
  );
  fireEvent.click(container.querySelector(".recharts-line-dot")!);
  expect(click).toHaveBeenCalledWith(
    expect.objectContaining({
      value: 8,
      row: { 日期: "2026-12-04", 单均亏损: 8 },
    }),
  );
  rerender(line(result));
  await waitFor(() =>
    expect(container.querySelectorAll(".recharts-line-dot")).toHaveLength(4),
  );
});
