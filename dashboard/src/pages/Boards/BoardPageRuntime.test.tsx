import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import BoardPageRuntime from "./BoardPageRuntime";
import CodeWidget from "./CodeWidget";
import { type WidgetInput } from "./codeRuntime";
import { parseWidgetMarkup } from "./widgetMarkup";

vi.mock("../../context/ThemeContext", () => ({
  useTheme: () => ({ isDark: false }),
}));

const table = {
  id: "private",
  recipe: "secret",
  title: "one",
  source: "inventory",
  scope: "current",
  columns: ["code", "value"],
  rows: [["east", 20]],
  fetchedAt: "2026-11-11T00:00:00Z",
  warnings: ["partial"],
};
const second = {
  ...table,
  id: "other",
  title: "two",
  source: "sales",
  rows: [
    ["west", 0],
    ["south", null],
  ],
};
const tables = { t1: table, t2: second };
const code = "function render(){return 'OK'}";

class FakeWorker {
  onmessage?: (e: MessageEvent) => void;
  postMessage = vi.fn(
    ({ input }: { input: WidgetInput }) =>
      this.onmessage?.(
        new MessageEvent("message", {
          data: { state: { index: 1 }, nodes: [input.title] },
        }),
      ),
  );
  terminate = vi.fn();
}
class FakeChannel {
  port1 = {
    close: vi.fn(),
    onmessage: null as ((e: MessageEvent) => void) | null,
    postMessage: vi.fn(),
  };
  port2 = {};
  send(kind: string, data: Record<string, unknown> = {}) {
    act(
      () =>
        this.port1.onmessage?.(
          new MessageEvent("message", { data: { kind, revision: 1, ...data } }),
        ),
    );
  }
}
const workers: FakeWorker[] = [];
const channels: FakeChannel[] = [];
beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(
    HTMLIFrameElement.prototype,
    "getBoundingClientRect",
  ).mockReturnValue(new DOMRect(0, 0, 900, 200));
  vi.stubGlobal(
    "Worker",
    class extends FakeWorker {
      constructor() {
        super();
        workers.push(this);
      }
    },
  );
  vi.stubGlobal(
    "MessageChannel",
    class extends FakeChannel {
      constructor() {
        super();
        channels.push(this);
      }
    },
  );
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  workers.length = channels.length = 0;
});
async function mountFrame(frame: HTMLIFrameElement) {
  vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
  fireEvent.load(frame);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(90);
  });
  return channels[channels.length - 1];
}

it("isolates table aliases and maps zero, not the guest's claimed value, to the clicked cell", async () => {
  const pick = vi.fn();
  const ready = vi.fn();
  const { container } = render(
    <BoardPageRuntime
      code={code}
      title="Summary"
      tables={{ ...tables, constructor: table, t01: table }}
      onPoint={pick}
      onReady={ready}
    />,
  );
  const frame = container.querySelector("iframe")!;
  const channel = await mountFrame(frame);
  expect(frame).toHaveAttribute("sandbox", "allow-scripts");
  const { input } = workers[0].postMessage.mock.calls[0][0];
  expect(input).toMatchObject({
    width: 900,
    title: "Summary",
    tables: {
      t1: { title: "one" },
      t2: { title: "two", warnings: ["partial"] },
    },
  });
  expect(JSON.stringify(input)).not.toMatch(
    /"id"|private|recipe|secret|constructor|t01/,
  );
  expect(channel.port1.postMessage).toHaveBeenCalledWith(
    expect.objectContaining({ page: true }),
  );
  channel.send("size", { height: 1320 });
  channel.send("painted");
  expect(ready).toHaveBeenCalledWith(null);
  expect(frame.style.height).toBe("1320px");
  for (const bad of [
    { table: "t0" },
    { table: "t3" },
    { table: "constructor" },
    { table: "__proto__" },
    { table: undefined },
    { row: 1 },
    { col: 9 },
    { row: -1 },
    { row: 0.5 },
    { col: "1" },
    { revision: 0 },
  ])
    channel.send("point", { table: "t2", row: 0, col: 1, ...bad });
  expect(pick).not.toHaveBeenCalled();
  channel.send("point", { table: "t2", row: 0, col: 1, value: 777 });
  expect(pick).toHaveBeenCalledWith("t2", {
    field: "value",
    value: 0,
    source: "sales",
    scope: "current",
    row: { code: "west", value: 0 },
  });
  channel.send("point", { table: "t1", row: 0, col: 1 });
  expect(pick).toHaveBeenLastCalledWith(
    "t1",
    expect.objectContaining({ source: "inventory", value: 20 }),
  );
  channel.send("size", { height: 1e10 });
  expect(frame.style.height).toBe("32768px");
});

it("renders local actions in a fresh VM and drops old state, old ports and data after a filter or grant change", async () => {
  const onPoint = vi.fn();
  const page = (next: Record<string, typeof table>) => (
    <BoardPageRuntime
      title="test"
      code={code}
      tables={next}
      onPoint={onPoint}
    />
  );
  const { container, rerender } = render(page({ t1: table }));
  const frame = container.querySelector("iframe")!;
  const channel = await mountFrame(frame);
  channel.send("painted");
  await act(async () =>
    channel.send("action", { action: "sort", value: "asc" }),
  );
  expect(workers[1].postMessage.mock.calls[0][0].input).toMatchObject({
    state: { index: 1 },
    event: { action: "sort", value: "asc" },
  });
  rerender(page({ t1: { ...table } }));
  expect(container.querySelector("iframe")).toBe(frame);
  expect(workers).toHaveLength(2);
  const previous = channel.port1.onmessage;
  rerender(page({ t1: { ...table, rows: [] } }));
  expect(frame).not.toBeInTheDocument();
  expect(channel.port1.close).toHaveBeenCalled();
  previous?.(
    new MessageEvent("message", {
      data: { kind: "point", table: "t1", row: 0, col: 1, revision: 2 },
    }),
  );
  expect(onPoint).not.toHaveBeenCalled();
  const next = container.querySelector("iframe")!;
  expect(next.style.visibility).toBe("hidden");
  await mountFrame(next);
  expect(workers[2].postMessage.mock.calls[0][0].input).toMatchObject({
    state: {},
    event: null,
    tables: { t1: { rows: [] } },
  });
  rerender(page({}));
  expect(next).not.toBeInTheDocument();
  await mountFrame(container.querySelector("iframe")!);
  expect(workers[3].postMessage.mock.calls[0][0].input).toMatchObject({
    tables: {},
  });
});

it("preserves the single-card ABI and its compact height", async () => {
  const pick = vi.fn();
  const { container } = render(
    <CodeWidget table={table} code={code} onPoint={pick} />,
  );
  const frame = container.querySelector("iframe")!;
  const channel = await mountFrame(frame);
  channel.send("painted");
  channel.send("size", { height: 2500 });
  expect(frame.style.height).toBe("640px");
  channel.send("point", { row: 0, col: 1 });
  expect(pick).toHaveBeenCalledWith(
    expect.objectContaining({ field: "value", value: 20, source: "inventory" }),
  );
  const { input } = workers[0].postMessage.mock.calls[0][0];
  expect(input).not.toHaveProperty("tables");
  expect(input).toMatchObject({ rows: table.rows, columns: table.columns });
});

it("keeps table aliases alongside validated row/column attributes", () => {
  expect(
    parseWidgetMarkup(
      '<button data-table="t1" data-row="0" data-col="1">A</button>',
    )[0],
  ).toMatchObject({
    attrs: [
      ["data-table", "t1"],
      ["data-row", "0"],
      ["data-col", "1"],
    ],
  });
});
