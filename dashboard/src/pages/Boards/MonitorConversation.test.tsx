import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { boardMonitorsApi as api } from "../../api/modules/boardMonitors";
import type { BoardMonitor, MonitorInput } from "../../api/types/boardMonitors";
import type { Board } from "./types";
import { useBoards } from "./model";
import MonitorConversation from "./MonitorConversation";

vi.mock("../../api/modules/boardMonitors", () => ({
  boardMonitorsApi: { save: vi.fn(), preview: vi.fn(), plan: vi.fn() },
}));
vi.mock("./model", () => ({
  useBoards: vi.fn(),
  metricLabel: (id: string) => id,
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));
const board: Board = {
  id: "line",
  name: "Line",
  refreshMinutes: 5,
  page: { prompt: "Private page", code: "Private code" },
  cards: [
    {
      id: "note",
      title: "Notes",
      type: "note",
      metrics: [],
      width: 2,
      note: "Private note",
    },
    {
      id: "report",
      title: "Daily report",
      type: "table",
      metrics: [],
      width: 2,
      recipe: "opaque",
    },
    {
      id: "chart",
      title: "Chart",
      type: "widget",
      metrics: [],
      width: 1,
      smart: { sourceIds: ["report"], prompt: "Private chart" },
    },
  ],
};
const input: MonitorInput = {
  boardId: board.id,
  boardName: board.name,
  cardId: "report",
  cardTitle: "Daily report",
  metrics: [],
  recipe: "opaque",
  name: "Completed",
  unit: "pcs",
  left: { field: "Count", agg: "sum" },
  op: "value",
  target: 100,
  filter: { field: "Area", value: "A" },
  comparison: "lt",
  threshold: 10,
  consecutive: 2,
  intervalMinutes: 15,
  enabled: true,
  notifyRecovery: true,
};
const reading = { value: 0, error: "" };
const props = { board, initialPrompt: "Set an alert", onClose: vi.fn() };
const key = "boards.monitorChat.";
function load(value: Board) {
  vi.mocked(useBoards).mockReturnValue([
    { boards: [value], activeId: value.id },
    vi.fn(),
  ]);
}
function send(text: string) {
  const field = screen.getByLabelText(key + "prompt");
  fireEvent.change(field, { target: { value: text } });
  fireEvent.keyDown(field, { key: "Enter", keyCode: 13 });
}
beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  load(board);
  vi.mocked(api.save).mockResolvedValue({
    ...input,
    id: "new",
  } as BoardMonitor);
  vi.mocked(api.plan).mockResolvedValue({ input, reading });
  return () => void styles.mockRestore();
});
afterEach(() => vi.resetAllMocks());

it("sends one scoped request, handles clarification and requires an explicit confirmation", async () => {
  vi.mocked(api.plan).mockResolvedValueOnce({ question: "Which area?" });
  render(
    <StrictMode>
      <MonitorConversation {...props} initialCardId="report" />
    </StrictMode>,
  );
  expect(await screen.findByText("Which area?")).toBeInTheDocument();
  expect(api.plan).toHaveBeenCalledOnce();
  const body = vi.mocked(api.plan).mock.calls[0][0];
  expect(body.cards).toEqual([
    {
      id: "report",
      title: "Daily report",
      position: 2,
      metrics: [],
      recipe: "opaque",
    },
    { id: "chart", title: "Chart", position: 3, metrics: [], recipe: "opaque" },
  ]);
  expect(JSON.stringify(body)).not.toContain("Private");
  expect(body.focusId).toBe("report");
  send("Area A");
  expect(await screen.findByText("0pcs")).toBeInTheDocument();
  expect(screen.getByText("Area = A")).toBeInTheDocument();
  expect(vi.mocked(api.plan).mock.calls[1][0].history).toEqual([
    "Set an alert",
    "Which area?",
  ]);
  send("确认保存之前改为5分钟");
  await screen.findByText(key + "confirm");
  expect(vi.mocked(api.plan).mock.calls[2][0].draft).toEqual(input);
  expect(api.save).not.toHaveBeenCalled();
  const notice = vi.fn();
  window.addEventListener("octop:board-notice", notice, { once: true });
  send("确认保存");
  await screen.findByText(key + "saved");
  expect(api.save).toHaveBeenCalledWith(input, undefined, undefined);
  expect(notice).toHaveBeenCalledOnce();
  vi.mocked(api.plan).mockResolvedValueOnce({
    input: { ...input, threshold: 50 },
    previous: input,
    monitorId: "new",
    reading,
  });
  send("Change the threshold to 50");
  fireEvent.click(await screen.findByText(key + "confirm"));
  await screen.findByText(key + "saved");
  expect(vi.mocked(api.plan).mock.calls[3][0].monitorId).toBe("new");
  expect(api.save).toHaveBeenLastCalledWith(
    { ...input, threshold: 50 },
    "new",
    input,
  );
});

it("rejects an unavailable reading before activation and retries the same input", async () => {
  vi.mocked(api.plan).mockResolvedValueOnce({
    input,
    reading: { error: "Not available", value: null },
  });
  vi.mocked(api.preview).mockResolvedValueOnce(reading);
  render(<MonitorConversation {...props} />);
  await screen.findByText("Not available");
  expect(screen.getByText(key + "confirm").closest("button")).toBeDisabled();
  fireEvent.click(screen.getByText(key + "retry"));
  await screen.findByText("0pcs");
  expect(api.preview).toHaveBeenCalledWith(input);
  expect(api.save).not.toHaveBeenCalled();
});

it("can pause an existing alert without a fresh result", async () => {
  const paused = { ...input, enabled: false };
  vi.mocked(api.plan).mockResolvedValueOnce({
    input: paused,
    previous: input,
    monitorId: "old",
  });
  render(<MonitorConversation {...props} initialMonitorId="old" />);
  fireEvent.click(await screen.findByText(key + "confirm"));
  await screen.findByText(key + "saved");
  expect(api.save).toHaveBeenCalledWith(paused, "old", input);
});

it("does not activate an old draft while waiting for clarification", async () => {
  render(<MonitorConversation {...props} />);
  await screen.findByText(key + "confirm");
  vi.mocked(api.plan).mockResolvedValueOnce({ question: "Which value?" });
  send("Raise it");
  await screen.findByText("Which value?");
  expect(screen.queryByText(key + "confirm")).toBeNull();
  expect(api.save).not.toHaveBeenCalled();
});

it("detects a replaced source or concurrent change instead of overwriting it", async () => {
  const old = { ...input, threshold: 15 };
  vi.mocked(api.plan)
    .mockResolvedValueOnce({
      input,
      previous: old,
      monitorId: "existing",
      reading,
    })
    .mockResolvedValueOnce({
      input,
      previous: { ...old, threshold: 18 },
      monitorId: "existing",
      reading,
    });
  const ui = render(<MonitorConversation {...props} />);
  await screen.findByText(key + "confirm");
  expect(screen.getByText(/15pcs/).tagName).toBe("DEL");
  send("Lower it to 8");
  await screen.findByText(key + "conflict");
  expect(screen.queryByText(key + "confirm")).toBeNull();
  ui.unmount();
  const next = render(<MonitorConversation {...props} />);
  await screen.findByText(key + "confirm");
  load({
    ...board,
    cards: board.cards.map((card) => ({ ...card, recipe: "different" })),
  });
  next.rerender(<MonitorConversation {...props} />);
  expect(screen.queryByText(key + "confirm")).toBeNull();
  expect(screen.getByText(key + "conflict")).toBeInTheDocument();
  expect(api.save).not.toHaveBeenCalled();
});

it("aborts an in-flight preview when closed and never writes", async () => {
  vi.mocked(api.plan).mockReturnValueOnce(new Promise(() => {}));
  const ui = render(<MonitorConversation {...props} />);
  await waitFor(() => expect(api.plan).toHaveBeenCalledOnce());
  const signal = vi.mocked(api.plan).mock.calls[0][1];
  ui.unmount();
  expect(signal.aborted).toBe(true);
  expect(api.save).not.toHaveBeenCalled();
});

it("does not retry a stale edit as a create when the saved revision has changed", async () => {
  const old = { ...input, threshold: 12 };
  vi.mocked(api.plan).mockResolvedValueOnce({
    input,
    previous: old,
    monitorId: "existing",
    reading,
  });
  vi.mocked(api.save).mockRejectedValueOnce(
    new Error(
      JSON.stringify({ error: { code: "ENTERPRISE_RESOURCE_CONFLICT" } }),
    ),
  );
  render(<MonitorConversation {...props} initialMonitorId="existing" />);
  fireEvent.click(await screen.findByText(key + "confirm"));
  await screen.findByText(key + "conflict");
  expect(api.save).toHaveBeenCalledOnce();
  expect(api.save).toHaveBeenCalledWith(input, "existing", old);
  expect(screen.queryByText(key + "confirm")).toBeNull();
});
