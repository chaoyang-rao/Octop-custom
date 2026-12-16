import { MemoryRouter } from "react-router-dom";
import { fireEvent, render, screen } from "@testing-library/react";
import { App } from "antd";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { previewBoardEdit } from "../../../api/modules/boards";
import { boardMonitorsApi } from "../../../api/modules/boardMonitors";
import ChatBoardEdit from "./ChatBoardEdit";

const user = vi.hoisted(() => ({
  id: 84,
  username: "editor",
  role: "user",
  permissions: ["connector_enabled"],
}));
vi.mock("../../../api/modules/boards", () => ({ previewBoardEdit: vi.fn() }));
vi.mock("../../../api/modules/boardMonitors", () => ({
  boardMonitorsApi: { plan: vi.fn(), save: vi.fn() },
}));
vi.mock("../../../i18n", () => ({ default: { t: (key: string) => key } }));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => user,
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

beforeEach(() => {
  user.permissions = ["connector_enabled"];
  vi.mocked(boardMonitorsApi.plan).mockResolvedValue({
    question: "Which threshold?",
  });
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  vi.mocked(previewBoardEdit).mockImplementation(async ({ cards }) => ({
    updates: [{ id: cards[0].id, type: "table" }],
  }));
  return () => void styles.mockRestore();
});
afterEach(() => {
  localStorage.clear();
  vi.mocked(previewBoardEdit).mockReset();
  vi.mocked(boardMonitorsApi.plan).mockReset();
  vi.mocked(boardMonitorsApi.save).mockReset();
});

it("opens the shared editor and previews a chat request without changing the board", async () => {
  const prompt = "帮我把工作台第一张图改成表格，不要改其他";
  render(
    <MemoryRouter initialEntries={["/chat"]}>
      <App>
        <ChatBoardEdit prompt={prompt} onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  await screen.findByText("boards.edit.apply");
  expect(previewBoardEdit).toHaveBeenCalledTimes(1);
  expect(vi.mocked(previewBoardEdit).mock.calls[0][0].prompt).toBe(prompt);
  expect(localStorage.length).toBe(0);
  fireEvent.click(screen.getByText("boards.edit.apply"));
  expect(
    JSON.parse(localStorage.getItem(localStorage.key(0)!)!).boards[0].cards[0]
      .type,
  ).toBe("table");
});

it("keeps the whole instruction pending until an ambiguous target is resolved", async () => {
  const prompt = "调整未找到的看板，将第一张图改为表格";
  render(
    <MemoryRouter initialEntries={["/chat"]}>
      <App>
        <ChatBoardEdit prompt={prompt} onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  expect(screen.getByText("boardChat.confirmTarget")).toBeInTheDocument();
  expect(previewBoardEdit).not.toHaveBeenCalled();
  fireEvent.mouseDown(screen.getByRole("combobox"));
  fireEvent.click(await screen.findByText("boards.overview"));
  fireEvent.click(screen.getByText("boardChat.previewEdit"));
  await screen.findByText("boards.edit.apply");
  expect(vi.mocked(previewBoardEdit).mock.calls[0][0].prompt).toBe(prompt);
  expect(localStorage.length).toBe(0);
});

it("routes the active board's alert to a preview, without editing its page or saving a rule", async () => {
  const prompt = "订单量超过1000单就提醒我";
  const layout = JSON.stringify({
    activeId: "page",
    boards: [
      {
        id: "page",
        name: "Morning",
        refreshMinutes: 15,
        page: { code: "hidden code", prompt: "hidden prompt" },
        cards: [
          {
            id: "card",
            title: "Orders",
            type: "kpi",
            width: 1,
            metrics: ["negative_count"],
          },
        ],
      },
    ],
  });
  localStorage.setItem("octop:boards:v1:84:editor", layout);
  render(
    <MemoryRouter initialEntries={["/chat"]}>
      <App>
        <ChatBoardEdit prompt={prompt} onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  await screen.findByText("Which threshold?");
  expect(boardMonitorsApi.plan).toHaveBeenCalledOnce();
  const [input] = vi.mocked(boardMonitorsApi.plan).mock.calls[0];
  expect(input).toMatchObject({
    boardId: "page",
    prompt,
    cards: [{ id: "card" }],
  });
  expect(JSON.stringify(input)).not.toContain("hidden");
  expect(boardMonitorsApi.save).not.toHaveBeenCalled();
  expect(previewBoardEdit).not.toHaveBeenCalled();
  expect(localStorage.getItem("octop:boards:v1:84:editor")).toBe(layout);
});

it("requires connector permissions before opening the monitor planner", async () => {
  user.permissions = [];
  render(
    <MemoryRouter initialEntries={["/chat"]}>
      <App>
        <ChatBoardEdit prompt="开启质退率预警" onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  await screen.findByText("common.noPermissionHint");
  expect(boardMonitorsApi.plan).not.toHaveBeenCalled();
  expect(previewBoardEdit).not.toHaveBeenCalled();
});
