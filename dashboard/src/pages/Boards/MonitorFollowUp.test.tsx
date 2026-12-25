import { createInstance } from "i18next";
import zh from "../../locales/zh.json";
import en from "../../locales/en.json";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { askBoard } from "../../api/modules/boards";
import { boardMonitorsApi as api } from "../../api/modules/boardMonitors";
import type { BoardMonitor } from "../../api/types/boardMonitors";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import MonitorCenter from "./MonitorCenter";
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
vi.mock("../../api/modules/boards", () => ({
  askBoard: vi.fn(),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));

const at = "2026-12-01T18:29:00Z";
const later = "2026-12-01T19:10:00Z";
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
  ],
};
const table: BoardTable = {
  id: "data",
  title: "Checks",
  source: "Quality",
  scope: "Today",
  columns: ["Team", "Completed"],
  rows: [["First", 4]],
  fetchedAt: later,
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
  op: "value",
  comparison: "lt",
  threshold: 10,
  consecutive: 1,
  intervalMinutes: 30,
  enabled: true,
  notifyRecovery: true,
  deliveryMode: "summary",
  severity: "normal",
  value: 8,
  status: "alert",
  streak: 1,
  checkedAt: later,
  error: "",
  events: [
    {
      id: "event",
      kind: "alert",
      message: "Check goal",
      at,
      read: false,
      channel: "app",
      value: 3,
      threshold: 10,
      comparison: "lt",
      unit: "%",
      delivered: true,
    },
  ],
};

beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((element) => computed(element));
  vi.mocked(api.settings).mockResolvedValue({
    quietStart: null,
    quietEnd: null,
  });
  vi.mocked(askBoard).mockResolvedValue({
    answer: "Because completion dropped.",
    warnings: ["Numbers checked"],
  });
  return () => void styles.mockRestore();
});
afterEach(() => vi.clearAllMocks());

it("shows trigger and current values with distinct times and asks only after click", async () => {
  render(
    <MonitorCenter
      board={board}
      datasets={{ data: table }}
      monitors={[monitor]}
      reload={vi.fn().mockResolvedValue(undefined)}
      onClose={vi.fn()}
      initialEvents
    />,
  );
  await waitFor(() => expect(screen.getByText("Check goal")).toBeVisible());
  expect(screen.getByText(/boards\.monitor\.snapshot/)).toBeVisible();
  expect(screen.getByText(/3%/)).toBeVisible();
  expect(screen.getByText(/boards\.monitor\.currentValue/)).toBeVisible();
  expect(screen.getByText(/8%/)).toBeVisible();
  expect(
    screen.getAllByText(formatServerIsoDateTime(at, "Asia/Shanghai")).length,
  ).toBeGreaterThan(0);
  expect(
    screen.getByText(formatServerIsoDateTime(later, "Asia/Shanghai")),
  ).toBeVisible();
  expect(askBoard).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("boards.monitor.ask"));
  await waitFor(() =>
    expect(screen.getByText("Because completion dropped.")).toBeVisible(),
  );
  expect(screen.getByText("Numbers checked")).toBeVisible();
  expect(askBoard).toHaveBeenCalledOnce();
  const [prompt, tables] = vi.mocked(askBoard).mock.calls[0];
  expect(prompt).toContain("boards.monitor.askPrompt");
  expect(tables).toEqual([table]);
  expect(JSON.stringify(tables)).not.toContain("sealed");
});

it.each([
  ["zh", zh],
  ["en", en],
] as const)(
  "includes actual values and both timestamps in %s",
  async (lng, translation) => {
    const i = createInstance();
    await i.init({ lng, resources: { [lng]: { translation } } });
    const prompt = i.t("boards.monitor.askPrompt", {
      triggeredAt: "09:30",
      checkedAt: "10:00",
      threshold: "10%",
      triggerValue: "3%",
      currentValue: "8%",
    });
    for (const v of ["09:30", "10:00", "10%", "3%", "8%"])
      expect(prompt).toContain(v);
    expect(prompt).not.toContain("{");
  },
);
