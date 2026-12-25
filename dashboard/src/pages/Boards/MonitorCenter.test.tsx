import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { boardMonitorsApi as api } from "../../api/modules/boardMonitors";
import type { BoardMonitor } from "../../api/types/boardMonitors";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import MonitorCenter, { MonitorStatus } from "./MonitorCenter";
import type { Board, BoardTable } from "./types";

vi.mock("../../api/modules/boardMonitors", () => ({
  boardMonitorsApi: {
    save: vi.fn(),
    preview: vi.fn(),
    check: vi.fn(),
    toggle: vi.fn(),
    remove: vi.fn(),
    read: vi.fn(),
    settings: vi.fn(),
    saveSettings: vi.fn(),
  },
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));

const board: Board = {
  id: "board",
  name: "Operations",
  refreshMinutes: 30,
  cards: [
    {
      id: "data",
      type: "table",
      width: 2,
      metrics: [],
      recipe: "sealed",
      title: "Checks",
    },
    {
      id: "widget",
      type: "widget",
      width: 1,
      metrics: [],
      smart: { sourceIds: ["data"], prompt: "Chart" },
      title: "Chart",
    },
    { id: "rate", type: "kpi", width: 1, metrics: ["b_rate"] },
    { id: "note", type: "note", width: 1, metrics: [], note: "Text" },
  ],
};
const at = "2026-12-01T18:29:00Z";
const table: BoardTable = {
  id: "data",
  title: "Checks",
  source: "Quality",
  scope: "Today",
  columns: ["Team", "Completed", "Goal"],
  rows: [
    ["First", 0, 12],
    ["Secret", 9, 12],
  ],
  fetchedAt: at,
  warnings: [],
};
const monitor: BoardMonitor = {
  id: "rule",
  boardId: board.id,
  boardName: board.name,
  cardId: "data",
  cardTitle: table.title,
  recipe: "sealed",
  metrics: [],
  name: "Completion",
  unit: "%",
  left: { field: "Completed", agg: "sum" },
  op: "percent",
  right: { field: "Goal", agg: "sum" },
  comparison: "lt",
  threshold: 10,
  consecutive: 2,
  intervalMinutes: 30,
  enabled: true,
  notifyRecovery: true,
  target: 0,
  value: 0,
  status: "alert",
  streak: 2,
  checkedAt: at,
  error: "",
  events: [
    {
      id: "event",
      kind: "alert",
      message: "Check goal",
      at,
      read: false,
      channel: "app",
    },
  ],
};
const props = {
  board,
  datasets: {
    data: table,
    rate: { ...table, id: "rate", rows: [["Rate", 12, 3, "%"]] },
  },
  monitors: [monitor],
  reload: vi.fn().mockResolvedValue(undefined),
  onClose: vi.fn(),
};
const key = "boards.monitor.";
beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((element) => computed(element));
  vi.mocked(api.preview).mockResolvedValue({ value: 0, error: "" });
  vi.mocked(api.save).mockResolvedValue(monitor);
  vi.mocked(api.settings).mockResolvedValue({
    quietStart: null,
    quietEnd: null,
  });
  vi.mocked(api.saveSettings).mockResolvedValue({
    quietStart: null,
    quietEnd: null,
  });
  return () => void styles.mockRestore();
});
afterEach(() => vi.clearAllMocks());

async function select(label: string, option: string, index = 0) {
  fireEvent.mouseDown(screen.getAllByLabelText(key + label)[index]);
  fireEvent.click(
    await screen.findByText(option, {
      selector:
        ".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option-content",
    }),
  );
}
function enter(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(key + label), { target: { value } });
}

it("tests a linked widget's filtered ratio without sending data rows or triggering reminders", async () => {
  render(<MonitorCenter {...props} initialCardId="widget" />);
  await select("aggregate", key + "sum");
  await select("formula", key + "percent");
  await select("dimension", "Team");
  expect(screen.getByText("common.save").closest("button")).toBeDisabled();
  enter("equals", "First");
  enter("definition", "Compared with goal");
  enter("target", "0");
  fireEvent.click(screen.getByLabelText(key + "notify"));
  expect(screen.getByText("common.save").closest("button")).toBeDisabled();
  await select("operator", key + "lte");
  enter("threshold", "0");
  enter("consecutive", "3");
  enter("interval", "7");
  fireEvent.click(screen.getByText(key + "preview"));
  expect(await screen.findByText("0%")).toBeVisible();
  expect(api.save).not.toHaveBeenCalled();
  expect(api.check).not.toHaveBeenCalled();
  const input = vi.mocked(api.preview).mock.calls[0][0];
  expect(input).toMatchObject({
    cardId: "widget",
    recipe: "sealed",
    metrics: [],
    op: "percent",
    unit: "%",
    threshold: 0,
    target: 0,
    left: { field: "Completed", agg: "sum" },
    right: { field: "Goal", agg: "sum" },
    filter: { field: "Team", value: "First" },
    definition: "Compared with goal",
    comparison: "lte",
    consecutive: 3,
    intervalMinutes: 7,
  });
  expect(JSON.stringify(input)).not.toContain("Secret");
  enter("threshold", "1");
  expect(screen.queryByText("0%")).toBeNull();
  fireEvent.click(screen.getByText("common.save"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledOnce());
  expect(api.save).toHaveBeenCalledWith({ ...input, threshold: 1 }, undefined);
});

it("uses stable metric identifiers for period comparisons and saves a metric without alerts", async () => {
  render(<MonitorCenter {...props} initialCardId="rate" />);
  await select("formula", key + "change");
  fireEvent.click(screen.getByText("common.save"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledOnce());
  expect(api.save).toHaveBeenCalledWith(
    expect.objectContaining({
      metrics: ["b_rate"],
      name: "boards.metrics.b_rate",
      left: { field: "b_rate", agg: "first" },
      right: { field: "b_rate.previous", agg: "first" },
      op: "change",
      unit: "%",
      comparison: "none",
    }),
    undefined,
  );
});

it("shows both the source and server time and marks reminders read only after user action", async () => {
  render(<MonitorCenter {...props} initialEvents />);
  await waitFor(() => expect(screen.getByText("Check goal")).toBeVisible());
  expect(screen.getByText(/boards\.monitor\.app/)).toBeVisible();
  expect(
    screen.getByText(formatServerIsoDateTime(at, "Asia/Shanghai")),
  ).toBeVisible();
  expect(api.read).not.toHaveBeenCalled();
  const notice = vi.fn();
  window.addEventListener("octop:board-notice", notice, { once: true });
  fireEvent.click(screen.getByText(key + "read"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledOnce());
  expect(api.read).toHaveBeenCalledWith("rule");
  expect(notice).toHaveBeenCalledWith(
    expect.objectContaining({ detail: "monitor-center" }),
  );
});

it("retains an older query and drops runtime metadata and event messages on edit", async () => {
  const old = {
    ...monitor,
    recipe: "original",
    boardId: "other",
    incident: true,
  };
  render(<MonitorCenter {...props} monitors={[old]} />);
  fireEvent.click(screen.getByText("common.edit"));
  enter("name", "Edited");
  fireEvent.click(screen.getByText("common.save"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledOnce());
  expect(api.save).toHaveBeenCalledWith(
    expect.objectContaining({
      recipe: "original",
      name: "Edited",
      boardId: "other",
    }),
    "rule",
  );
  const input = vi.mocked(api.save).mock.calls[0][0];
  for (const field of [
    "id",
    "events",
    "incident",
    "status",
    "checkedAt",
    "error",
    "streak",
  ])
    expect(input).not.toHaveProperty(field);
});

it("runs, pauses and confirms deletion by rule id", async () => {
  render(<MonitorCenter {...props} />);
  fireEvent.click(screen.getByText(key + "check"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledTimes(1));
  expect(api.check).toHaveBeenCalledWith("rule");
  fireEvent.click(screen.getByRole("switch"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledTimes(2));
  expect(api.toggle).toHaveBeenCalledWith("rule", false);
  fireEvent.click(screen.getByText("common.delete"));
  await waitFor(() => expect(screen.getByText(key + "remove")).toBeVisible());
  expect(api.remove).not.toHaveBeenCalled();
  fireEvent.click(screen.getAllByText("common.delete")[1]);
  await waitFor(() => expect(props.reload).toHaveBeenCalledTimes(3));
  expect(api.remove).toHaveBeenCalledWith("rule");
});

it("keeps zero values and opens the configuration from the card status", () => {
  const open = vi.fn();
  render(<MonitorStatus monitors={[monitor]} onOpen={open} />);
  expect(screen.getByText("0%")).toBeVisible();
  fireEvent.click(screen.getByText(key + "alert"));
  expect(open).toHaveBeenCalledOnce();
});

it("blocks creation from a note-only board", async () => {
  render(
    <MonitorCenter
      {...props}
      board={{ ...board, cards: [board.cards[3]] }}
      monitors={[]}
    />,
  );
  await waitFor(() =>
    expect(screen.getByText("boards.smart.none")).toBeVisible(),
  );
  expect(screen.queryByText(key + "new")).toBeNull();
});

it("distinguishes an unavailable list from an empty list and allows retry", async () => {
  render(
    <MonitorCenter {...props} failed monitors={[]} initialCardId="data" />,
  );
  expect(screen.getByText(key + "failed")).toBeInTheDocument();
  expect(screen.queryByText(key + "empty")).toBeNull();
  fireEvent.click(screen.getByLabelText("common.refresh"));
  await waitFor(() => expect(props.reload).toHaveBeenCalledOnce());
});
