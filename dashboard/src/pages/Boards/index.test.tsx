import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import { StrictMode } from "react";
import BoardEditDialog from "./BoardEditDialog";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  fetchBoardMetrics,
  previewBoard,
  previewBoardEdit,
  refreshBoardCard,
} from "../../api/modules/boards";
import { boardMonitorsApi } from "../../api/modules/boardMonitors";
import type { SourceData, DynamicCard } from "./types";
import Boards from ".";

vi.mock("../../api/modules/boardMonitors", () => ({
  boardMonitorsApi: {
    list: async () => [],
    plan: vi.fn(),
    settings: async () => ({ quietStart: null, quietEnd: null }),
  },
}));
vi.mock("../../api/modules/boards", () => ({
  fetchBoardMetrics: vi.fn(),
  previewBoard: vi.fn(),
  previewBoardEdit: vi.fn(),
  refreshBoardCard: vi.fn(),
}));
vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 15, username: "board-user" }),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../context/AgentContext", () => ({ useAgent: () => ({}) }));

const source: SourceData = {
  source: "aftersales",
  status: "available",
  metrics: [{ id: "c_rate", value: 1.23, previous: 0, unit: "%" }],
  period: "2026-11-16 – 2026-11-22",
  comparison: "2026-11-09 – 2026-11-15",
  fetched_at: "2026-11-23T00:00:00.000Z",
  warnings: [],
};
function renderBoard(prompt = "") {
  return render(
    <MemoryRouter
      initialEntries={[{ pathname: "/boards", state: { boardPrompt: prompt } }]}
    >
      <App>
        <Boards />
      </App>
    </MemoryRouter>,
  );
}
const fetchMetrics = vi.mocked(fetchBoardMetrics);

beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  fetchMetrics.mockImplementation(async ([id]) => [{ ...source, source: id }]);
  return () => void styles.mockRestore();
});
afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  fetchMetrics.mockReset();
  vi.mocked(previewBoard).mockReset();
  vi.mocked(previewBoardEdit).mockReset();
  vi.mocked(refreshBoardCard).mockReset();
});

it("fetches once per source and discards previous data on revocation", async () => {
  renderBoard();
  expect(await screen.findAllByText("1.23%")).toHaveLength(2);
  expect(screen.getByText("0.00%")).toBeVisible();
  expect(fetchMetrics.mock.calls.map((call) => call[0])).toEqual([
    ["aftersales"],
    ["negative_profit"],
    ["production"],
  ]);
  fetchMetrics.mockImplementation(async ([id]) => [
    {
      ...source,
      source: id,
      status: "unavailable",
      warnings: ["access revoked"],
    },
  ]);
  fireEvent.click(screen.getByLabelText("boards.page.refresh"));
  await screen.findAllByText("access revoked");
  expect(screen.queryByText("1.23%")).toBeNull();
});

it("aborts when hidden and ignores a late result", async () => {
  let complete!: (rows: SourceData[]) => void;
  fetchMetrics.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        complete = resolve;
      }),
  );
  renderBoard();
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  expect(fetchMetrics.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => {
    complete([source]);
  });
  expect(screen.queryByText("1.23%")).toBeNull();
  hidden.mockRestore();
  fireEvent(document, new Event("visibilitychange"));
  expect(await screen.findAllByText("1.23%")).toHaveLength(2);
});

it("previews before saving and allows the selected layout to be reordered", async () => {
  vi.mocked(previewBoard).mockRejectedValue(new Error("offline"));
  renderBoard();
  fireEvent.change(screen.getByLabelText("boards.page.prompt"), {
    target: { value: "维修完成量和维修成功率" },
  });
  fireEvent.click(screen.getByText("boards.page.generate"));
  fireEvent.click(await screen.findByText("boards.dynamic.quick"));
  await screen.findByText("boards.dynamic.quickHint");
  expect(localStorage.length).toBe(0);
  fireEvent.click(screen.getByText("boards.page.create"));
  await waitFor(() => expect(screen.getAllByRole("region")).toHaveLength(2));
  const [first, second] = screen.getAllByRole("region");
  fireEvent.click(screen.getByText("boards.page.edit"));
  fireEvent.click(screen.getAllByLabelText("boards.page.moveAfter")[0]);
  expect(screen.getAllByRole("region")).toEqual([second, first]);
  expect(localStorage.length).toBe(1);
  expect(localStorage.getItem(localStorage.key(0)!)).not.toContain("1.23");
});

const liveResult: DynamicCard = {
  recipe: "query-reference",
  title: "设备状态",
  type: "bar",
  columns: ["正常", "维修中", "暂停"],
  rows: [[391, 17, 0]],
  source: "设备点检",
  tool: "dj_overview",
  scope: "截至今天",
  truncated: false,
  fetched_at: "2026-11-23T00:00:00.000Z",
};

it("previews dynamic MCP data, reruns the recipe, and clears denied values", async () => {
  vi.mocked(previewBoard).mockResolvedValueOnce({
    name: "设备监控",
    cards: [liveResult],
    refreshMinutes: 30,
    warnings: ["部分数据待核"],
  });
  vi.mocked(refreshBoardCard)
    .mockResolvedValueOnce({ ...liveResult, rows: [[421, 13, null]] })
    .mockRejectedValueOnce(
      new Error('Request failed: 403 - {"error":{"message":"无权访问"}}'),
    );
  renderBoard("统计设备状态");
  expect(screen.getByLabelText("boards.page.prompt")).toHaveValue(
    "统计设备状态",
  );
  expect(previewBoard).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("boards.page.generate"));
  await screen.findByText("部分数据待核");
  for (const label of [
    "391",
    "正常",
    "维修中",
    "17",
    "0",
    "dj_overview",
    "截至今天",
  ])
    expect(screen.getByText(label)).toBeInTheDocument();
  expect(localStorage.length).toBe(0);
  fireEvent.click(screen.getByText("boards.page.create"));
  await screen.findByText("421");
  expect(screen.queryByText("391")).toBeNull();
  expect(refreshBoardCard).toHaveBeenCalledWith(
    "query-reference",
    expect.any(AbortSignal),
  );
  const state = JSON.parse(localStorage.getItem(localStorage.key(0)!)!);
  expect(state.boards[1].cards[0].recipe).toBe("query-reference");
  expect(state.boards[1].cards[0]).not.toHaveProperty("rows");
  expect(state.boards[1].cards[0]).not.toHaveProperty("source");
  fireEvent.click(screen.getByLabelText("boards.page.refresh"));
  await screen.findByText("无权访问");
  expect(screen.queryByText("421")).toBeNull();
  expect(screen.queryByText("dj_overview")).toBeNull();
});

it("never substitutes a fixed KPI for an unsupported dynamic request", async () => {
  vi.mocked(previewBoard).mockResolvedValueOnce({
    name: "",
    cards: [],
    warnings: ["无匹配的数据源"],
    refreshMinutes: 0,
  });
  renderBoard("按品牌汇总销售量");
  fireEvent.click(screen.getByText("boards.page.generate"));
  await screen.findByText("无匹配的数据源");
  expect(screen.queryByText("boards.dynamic.quick")).toBeNull();
  expect(screen.queryByText("boards.page.preview")).toBeNull();
  expect(localStorage.length).toBe(0);
});

it("cancels a pending query without showing a late reply", async () => {
  let resolve!: (value: Awaited<ReturnType<typeof previewBoard>>) => void;
  vi.mocked(previewBoard).mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  renderBoard("按品类汇总");
  fireEvent.click(screen.getByText("boards.page.generate"));
  fireEvent.click(screen.getByText("boards.page.cancel"));
  expect(vi.mocked(previewBoard).mock.calls[0][1]?.aborted).toBe(true);
  await act(async () =>
    resolve({
      name: "取消",
      cards: [liveResult],
      refreshMinutes: 0,
      warnings: [],
    }),
  );
  expect(screen.queryByText("391")).toBeNull();
});

it("keeps requested previews through tab changes without competing refreshes", async () => {
  let resolve!: (value: Awaited<ReturnType<typeof previewBoard>>) => void;
  vi.mocked(previewBoard).mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  renderBoard("按状态统计");
  fireEvent.click(screen.getByText("boards.page.generate"));
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  hidden.mockRestore();
  fireEvent(document, new Event("visibilitychange"));
  expect(vi.mocked(previewBoard).mock.calls[0][1]?.aborted).toBe(false);
  await act(async () =>
    resolve({
      name: "点检",
      cards: [liveResult],
      refreshMinutes: 0,
      warnings: [],
    }),
  );
  expect(await screen.findByText("391")).toBeInTheDocument();
  expect(fetchMetrics).toHaveBeenCalledTimes(3);
  fireEvent.click(screen.getByText("boards.page.cancel"));
  await waitFor(() => expect(fetchMetrics).toHaveBeenCalledTimes(6));
  expect(localStorage.length).toBe(0);
});

const longResult: DynamicCard = {
  ...liveResult,
  type: "table",
  columns: ["区域", "数量"],
  rows: Array.from({ length: 123 }, (_, i) => ["区域 " + (i + 1), i + 1]),
};

function jumpToPage(number: number) {
  const page = screen
    .getByLabelText("boards.dynamic.pages")
    .querySelector("input")!;
  fireEvent.change(page, { target: { value: String(number) } });
  fireEvent.keyUp(page, {
    key: "Enter",
    keyCode: 13,
    target: { value: String(number) },
  });
}

it.each(["table", "bar", "kpi"] as const)(
  "pages 123 rows through the last %s page without re-querying",
  async (type) => {
    vi.mocked(previewBoard).mockResolvedValueOnce({
      cards: [{ ...longResult, type }],
      name: "区域分布",
      refreshMinutes: 15,
      warnings: [],
    });
    renderBoard("列出所有区域");
    fireEvent.click(screen.getByText("boards.page.generate"));
    await screen.findByText("区域 1");
    expect(screen.queryByText("区域 123")).toBeNull();
    fireEvent.change(screen.getByLabelText("boards.dynamic.perPage"), {
      target: { value: "50" },
    });
    expect(screen.getByText("区域 50")).toBeInTheDocument();
    expect(screen.queryByText("区域 51")).toBeNull();
    jumpToPage(3);
    expect(await screen.findByText("区域 123")).toBeInTheDocument();
    expect(screen.getByText("区域 101")).toBeInTheDocument();
    expect(screen.queryByText("区域 100")).toBeNull();
    expect(refreshBoardCard).not.toHaveBeenCalled();
    expect(previewBoard).toHaveBeenCalledTimes(1);
  },
);

it("shows a six-card preview, then refreshes all recipes with bounded parallelism", async () => {
  const cards = Array.from({ length: 6 }, (_, i) => ({
    ...liveResult,
    title: "点检 " + i,
    recipe: "r" + i,
  }));
  vi.mocked(previewBoard).mockResolvedValueOnce({
    cards,
    name: "六卡监控",
    refreshMinutes: 15,
    warnings: [],
  });
  const pending: (() => void)[] = [];
  vi.mocked(refreshBoardCard).mockImplementation(
    (recipe) =>
      new Promise((resolve) => {
        pending.push(() => resolve(cards.find((c) => c.recipe === recipe)!));
      }),
  );
  renderBoard("按六个基地取数");
  fireEvent.click(screen.getByText("boards.page.generate"));
  await screen.findByText("点检 5");
  expect(screen.getByText("boards.dynamic.cardCount")).toBeInTheDocument();
  fireEvent.click(screen.getByText("boards.page.create"));
  await waitFor(() => expect(refreshBoardCard).toHaveBeenCalledTimes(3));
  await act(async () => pending.splice(0).forEach((resolve) => resolve()));
  expect(refreshBoardCard).toHaveBeenCalledTimes(6);
  await act(async () => pending.splice(0).forEach((resolve) => resolve()));
  expect(screen.getAllByText("dj_overview")).toHaveLength(6);
  fireEvent.click(screen.getByLabelText("boards.page.refresh"));
  expect(refreshBoardCard).toHaveBeenCalledTimes(9);
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  await act(async () => pending.splice(0).forEach((resolve) => resolve()));
  expect(refreshBoardCard).toHaveBeenCalledTimes(9);
  expect(screen.queryByText("dj_overview")).toBeNull();
  hidden.mockRestore();
});

it("expands a saved Top N only on request and remembers the returned recipe", async () => {
  const limited = {
    ...longResult,
    truncated: true,
    rows: longResult.rows.slice(0, 50),
  };
  const expanded = { ...longResult, recipe: "all-rows" };
  vi.mocked(previewBoard).mockResolvedValueOnce({
    cards: [limited],
    name: "部分",
    refreshMinutes: 15,
    warnings: [],
  });
  vi.mocked(refreshBoardCard)
    .mockResolvedValueOnce(limited)
    .mockResolvedValue(expanded);
  renderBoard("列出前 50 个区域");
  fireEvent.click(screen.getByText("boards.page.generate"));
  fireEvent.click(await screen.findByText("boards.page.create"));
  const button = await screen.findByText("boards.dynamic.allRows");
  expect(refreshBoardCard).toHaveBeenCalledTimes(1);
  fireEvent.click(button);
  await waitFor(() =>
    expect(screen.queryByText("boards.dynamic.allRows")).toBeNull(),
  );
  expect(refreshBoardCard).toHaveBeenLastCalledWith(
    limited.recipe,
    expect.any(AbortSignal),
    true,
  );
  jumpToPage(7);
  expect(await screen.findByText("区域 123")).toBeInTheDocument();
  expect(localStorage.getItem(localStorage.key(0)!)).toContain("all-rows");
  expect(localStorage.getItem(localStorage.key(0)!)).not.toContain("区域 123");
  fireEvent.click(screen.getByLabelText("boards.page.refresh"));
  await waitFor(() =>
    expect(refreshBoardCard).toHaveBeenLastCalledWith(
      expanded.recipe,
      expect.any(AbortSignal),
    ),
  );
});

it("keeps the unlocked preview recipe on first save", async () => {
  const limited = {
    ...longResult,
    truncated: true,
    rows: longResult.rows.slice(0, 50),
  };
  const expanded = { ...longResult, recipe: "full-preview" };
  vi.mocked(previewBoard).mockResolvedValueOnce({
    cards: [limited],
    name: "区域",
    refreshMinutes: 15,
    warnings: [],
  });
  vi.mocked(refreshBoardCard).mockResolvedValue(expanded);
  renderBoard("查看区域");
  fireEvent.click(screen.getByText("boards.page.generate"));
  fireEvent.click(await screen.findByText("boards.dynamic.allRows"));
  await waitFor(() =>
    expect(screen.queryByText("boards.dynamic.allRows")).toBeNull(),
  );
  expect(localStorage.length).toBe(0);
  fireEvent.click(screen.getByText("boards.page.create"));
  await waitFor(() =>
    expect(refreshBoardCard).toHaveBeenLastCalledWith(
      expanded.recipe,
      expect.any(AbortSignal),
    ),
  );
  expect(localStorage.getItem(localStorage.key(0)!)).toContain("full-preview");
});

it("allows a follow-up to change a draft query before applying and undoing it", async () => {
  vi.mocked(previewBoardEdit)
    .mockImplementationOnce(async ({ cards }) => ({
      updates: [{ id: cards[0].id, position: 2, width: 3, type: "bar" }],
    }))
    .mockImplementationOnce(async ({ cards }) => ({
      updates: [{ id: cards[1].id, data: liveResult }],
    }));
  renderBoard();
  fireEvent.click(screen.getByText("boards.edit.current"));
  fireEvent.change(screen.getByLabelText("boards.page.prompt"), {
    target: { value: "第一张放第二位并加宽，改成柱图" },
  });
  fireEvent.click(screen.getByText("boards.edit.action"));
  await screen.findByText("boards.edit.apply");
  expect(localStorage.length).toBe(0);
  expect(previewBoardEdit).toHaveBeenCalledTimes(1);
  fireEvent.change(screen.getByLabelText("boards.edit.prompt"), {
    target: { value: "再改成设备状态统计" },
  });
  fireEvent.click(screen.getByText("boards.edit.send"));
  await screen.findByText("dj_overview");
  const [first, second] = vi
    .mocked(previewBoardEdit)
    .mock.calls.map(([input]) => input);
  expect(second.focusId).toBe(first.cards[0].id);
  expect(second.cards[1]).toMatchObject({
    id: first.cards[0].id,
    width: 3,
    type: "bar",
  });
  expect(second.history).toContain(first.prompt);
  expect(localStorage.length).toBe(0);
  vi.mocked(refreshBoardCard).mockResolvedValue(liveResult);
  fireEvent.click(screen.getByText("boards.edit.apply"));
  await screen.findByText("boards.edit.undo");
  const persisted = () =>
    JSON.parse(localStorage.getItem(localStorage.key(0)!)!).boards[0].cards;
  expect(persisted()[1]).toMatchObject({
    id: first.cards[0].id,
    width: 3,
    recipe: liveResult.recipe,
  });
  expect(persisted()[1]).not.toHaveProperty("rows");
  expect(persisted()[2].id).toBe(first.cards[2].id);
  fireEvent.click(screen.getByText("boards.edit.undo"));
  await screen.findByText("boards.edit.undone");
  expect(persisted()[0]).toMatchObject({
    id: first.cards[0].id,
    width: 1,
    type: "kpi",
  });
  expect(persisted()[0]).not.toHaveProperty("recipe");
});

it("opens the card menu with the exact target and discards a proposal without writing", async () => {
  vi.mocked(previewBoardEdit).mockImplementationOnce(async ({ focusId }) => ({
    updates: [{ id: focusId!, width: 2 }],
  }));
  renderBoard();
  fireEvent.click(screen.getAllByLabelText("boards.page.cardMenu")[2]);
  fireEvent.click(await screen.findByText("boards.edit.action"));
  expect(previewBoardEdit).not.toHaveBeenCalled();
  fireEvent.change(await screen.findByLabelText("boards.edit.prompt"), {
    target: { value: "加宽到两列" },
  });
  fireEvent.click(screen.getByText("boards.edit.send"));
  await screen.findByText("boards.edit.apply");
  const [input] = vi.mocked(previewBoardEdit).mock.calls[0];
  expect(input.focusId).toBe(input.cards[2].id);
  fireEvent.click(screen.getByText("boards.page.cancel"));
  await screen.findByText("boards.edit.discarded");
  expect(localStorage.length).toBe(0);
});

it("submits an initial request from chat once under StrictMode and asks a clarification", async () => {
  vi.mocked(previewBoardEdit).mockResolvedValue({
    question: "要改哪张卡？",
    updates: [],
  });
  render(
    <StrictMode>
      <MemoryRouter>
        <App>
          <BoardEditDialog initialPrompt="换成表格" onClose={() => {}} />
        </App>
      </MemoryRouter>
    </StrictMode>,
  );
  await screen.findByText("要改哪张卡？");
  expect(previewBoardEdit).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("boards.edit.apply")).toBeNull();
  expect(localStorage.length).toBe(0);
});

it("allows navigation from chat only after applying", async () => {
  const close = vi.fn();
  vi.mocked(previewBoardEdit).mockImplementationOnce(async ({ cards }) => ({
    updates: [{ id: cards[0].id, width: 2 }],
  }));
  render(
    <MemoryRouter initialEntries={["/chat"]}>
      <App>
        <BoardEditDialog initialPrompt="第一张变成双列" onClose={close} />
      </App>
    </MemoryRouter>,
  );
  const apply = await screen.findByText("boards.edit.apply");
  expect(screen.queryByText("boards.page.title")).toBeNull();
  fireEvent.click(apply);
  fireEvent.click(await screen.findByText("boards.page.title"));
  expect(close).toHaveBeenCalledTimes(1);
});

it("won't overwrite a newer board saved while a preview is open", async () => {
  vi.mocked(previewBoardEdit).mockImplementationOnce(async ({ cards }) => ({
    updates: [{ id: cards[0].id, width: 2 }],
  }));
  render(
    <MemoryRouter>
      <App>
        <BoardEditDialog initialPrompt="第一张改双列" onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  const confirm = await screen.findByText("boards.edit.apply");
  const key = "octop:boards:v1:15:board-user";
  const newer = JSON.stringify({
    activeId: "overview",
    boards: [{ id: "overview", name: "newer", refreshMinutes: 0, cards: [] }],
  });
  localStorage.setItem(key, newer);
  fireEvent(window, new StorageEvent("storage", { key, newValue: newer }));
  fireEvent.click(confirm);
  await screen.findByText("boards.edit.conflict");
  expect(localStorage.getItem(key)).toBe(newer);
});

it("accepts explicit confirmation and undo without sending note contents to the model", async () => {
  const key = "octop:boards:v1:15:board-user";
  const note = {
    id: "note",
    title: "Note",
    type: "note",
    metrics: [],
    width: 1,
    note: "do-not-send",
  };
  const initial = {
    activeId: "personal",
    boards: [
      { id: "personal", name: "My board", refreshMinutes: 0, cards: [note] },
    ],
  };
  localStorage.setItem(key, JSON.stringify(initial));
  vi.mocked(previewBoardEdit).mockResolvedValueOnce({
    updates: [{ id: "note", width: 3 }],
  });
  render(
    <MemoryRouter>
      <App>
        <BoardEditDialog initialPrompt="把笔记铺满一行" onClose={vi.fn()} />
      </App>
    </MemoryRouter>,
  );
  await screen.findByText("boards.edit.apply");
  expect(
    JSON.stringify(vi.mocked(previewBoardEdit).mock.calls[0][0]),
  ).not.toContain("do-not-send");
  for (const [text, expected] of [
    ["确认应用", 3],
    ["撤销", 1],
  ] as const) {
    fireEvent.change(screen.getByLabelText("boards.edit.prompt"), {
      target: { value: text },
    });
    fireEvent.click(screen.getByText("boards.edit.send"));
    await waitFor(() =>
      expect(JSON.parse(localStorage.getItem(key)!).boards[0].cards[0]).toEqual(
        { ...note, width: expected },
      ),
    );
  }
  expect(previewBoardEdit).toHaveBeenCalledTimes(1);
});

it("keeps a metric draft intact when opening an in-app alert on the same page", async () => {
  function AlertAction() {
    const navigate = useNavigate();
    return (
      <button
        onClick={() => navigate("/boards", { state: { monitorEvents: true } })}
      >
        View notification
      </button>
    );
  }
  render(
    <MemoryRouter initialEntries={["/boards"]}>
      <App>
        <Boards />
        <AlertAction />
      </App>
    </MemoryRouter>,
  );
  await screen.findAllByText("1.23%");
  fireEvent.click(screen.getByLabelText("boards.monitor.title"));
  fireEvent.click(await screen.findByText("boards.monitor.new"));
  fireEvent.change(await screen.findByLabelText("boards.monitor.name"), {
    target: { value: "Unfinished KPI" },
  });
  fireEvent.click(screen.getByText("View notification"));
  await waitFor(() =>
    expect(screen.getByText("boards.monitor.noEvents")).toBeVisible(),
  );
  expect(screen.getByDisplayValue("Unfinished KPI")).toBeInTheDocument();
});

it.each(["new", "edit"])(
  "directs the %s workbench prompt to the monitor planner without changing the layout",
  async (mode) => {
    const plan = vi.mocked(boardMonitorsApi.plan);
    plan.mockReset().mockResolvedValue({ question: "Which threshold?" });
    renderBoard();
    if (mode === "edit")
      fireEvent.click(screen.getByText("boards.edit.current"));
    const text = "负利润单量超过 1000 单时提醒我";
    fireEvent.change(screen.getByLabelText("boards.page.prompt"), {
      target: { value: text },
    });
    fireEvent.click(screen.getByText("boards.monitorChat.entry"));
    await screen.findByText("Which threshold?");
    expect(plan).toHaveBeenCalledOnce();
    expect(plan.mock.calls[0][0]).toMatchObject({
      boardId: "overview",
      prompt: text,
    });
    expect(previewBoardEdit).not.toHaveBeenCalled();
    expect(previewBoard).not.toHaveBeenCalled();
    expect(localStorage.length).toBe(0);
  },
);

it("keeps the card in focus when switching from a card edit to alert setup", async () => {
  const plan = vi.mocked(boardMonitorsApi.plan);
  plan.mockReset().mockResolvedValue({ question: "Which threshold?" });
  renderBoard();
  fireEvent.click(screen.getAllByLabelText("boards.page.cardMenu")[0]);
  fireEvent.click(await screen.findByText("boards.edit.action"));
  fireEvent.change(screen.getByLabelText("boards.edit.prompt"), {
    target: { value: "给这张卡设置预警" },
  });
  fireEvent.click(screen.getByText("boards.edit.send"));
  await screen.findByText("Which threshold?");
  expect(plan.mock.calls[0][0].focusId).toBe("overview-1");
  expect(previewBoardEdit).not.toHaveBeenCalled();
});

it("auto-layouts a messy board with one click and lets the user undo it", async () => {
  const key = "octop:boards:v1:15:board-user";
  localStorage.setItem(
    key,
    JSON.stringify({
      activeId: "messy",
      boards: [
        {
          id: "messy",
          name: "Messy board",
          refreshMinutes: 0,
          cards: [
            {
              id: "t1",
              title: "Full table",
              type: "table",
              metrics: ["b_sales", "c_sales", "b_returns", "c_returns"],
              width: 2,
            },
            {
              id: "k1",
              title: "KPI one",
              type: "kpi",
              metrics: ["c_rate"],
              width: 2,
            },
            {
              id: "b1",
              title: "Bar one",
              type: "bar",
              metrics: ["b_rate", "c_rate"],
              width: 1,
            },
            {
              id: "k2",
              title: "KPI two",
              type: "kpi",
              metrics: ["repair_rate"],
              width: 1,
            },
          ],
        },
      ],
    }),
  );
  renderBoard();
  expect(
    screen.getAllByRole("region").map((el) => el.getAttribute("aria-label")),
  ).toEqual(["Full table", "KPI one", "Bar one", "KPI two"]);

  fireEvent.click(screen.getByText("boards.layout.auto"));
  await waitFor(() =>
    expect(
      screen.getAllByRole("region").map((el) => el.getAttribute("aria-label")),
    ).toEqual(["KPI one", "KPI two", "Bar one", "Full table"]),
  );
  const saved = JSON.parse(localStorage.getItem(key)!).boards[0].cards;
  expect(
    saved.map((c: { id: string; width: number }) => [c.id, c.width]),
  ).toEqual([
    ["k1", 1],
    ["k2", 1],
    ["b1", 3],
    ["t1", 3],
  ]);

  fireEvent.click(screen.getByText("boards.layout.undo"));
  await waitFor(() =>
    expect(
      screen.getAllByRole("region").map((el) => el.getAttribute("aria-label")),
    ).toEqual(["Full table", "KPI one", "Bar one", "KPI two"]),
  );
});

it("switches workbench skins in one click and persists the choice per board", async () => {
  renderBoard();
  const group = screen.getByRole("group", { name: "boards.themes.label" });
  expect(group).toBeInTheDocument();
  expect(
    document.querySelector('[data-board-theme="bento"]'),
  ).toBeInTheDocument();

  fireEvent.click(
    screen.getByRole("button", { name: "boards.themes.editorial" }),
  );
  await waitFor(() =>
    expect(
      document.querySelector('[data-board-theme="editorial"]'),
    ).toBeInTheDocument(),
  );
  const stored = () =>
    JSON.parse(localStorage.getItem(localStorage.key(0)!)!).boards[0];
  expect(stored().theme).toBe("editorial");

  fireEvent.click(
    screen.getByRole("button", { name: "boards.themes.terminal" }),
  );
  await waitFor(() =>
    expect(
      document.querySelector('[data-board-theme="terminal"]'),
    ).toBeInTheDocument(),
  );
  expect(stored().theme).toBe("terminal");
});

it("hides the duplicate top auto-layout control while in layout edit mode", async () => {
  renderBoard();
  await screen.findAllByText("1.23%");
  expect(screen.getByText("boards.layout.auto")).toBeInTheDocument();

  fireEvent.click(screen.getByText("boards.page.edit"));
  expect(screen.queryByText("boards.layout.auto")).toBeNull();
  expect(screen.getByText("boards.layout.smart")).toBeInTheDocument();

  fireEvent.click(screen.getByText("boards.page.finish"));
  expect(screen.getByText("boards.layout.auto")).toBeInTheDocument();
});

it("refreshes a single MCP card without re-querying sibling recipes", async () => {
  const key = "octop:boards:v1:15:board-user";
  localStorage.setItem(
    key,
    JSON.stringify({
      activeId: "multi",
      boards: [
        {
          id: "multi",
          name: "Two MCP cards",
          refreshMinutes: 0,
          cards: [
            {
              id: "c1",
              title: "First card",
              type: "table",
              metrics: [],
              width: 2,
              recipe: "recipe-1",
            },
            {
              id: "c2",
              title: "Second card",
              type: "table",
              metrics: [],
              width: 2,
              recipe: "recipe-2",
            },
          ],
        },
      ],
    }),
  );
  vi.mocked(refreshBoardCard).mockImplementation(async (recipe) => ({
    ...liveResult,
    type: "table",
    recipe,
    columns: ["Metric", "Value"],
    rows: [[recipe, recipe === "recipe-1" ? 10 : 20]],
  }));
  renderBoard();
  await screen.findByText("10");
  await screen.findByText("20");
  expect(refreshBoardCard).toHaveBeenCalledTimes(2);

  vi.mocked(refreshBoardCard).mockResolvedValueOnce({
    ...liveResult,
    type: "table",
    recipe: "recipe-1",
    columns: ["Metric", "Value"],
    rows: [["recipe-1", 99]],
  });
  fireEvent.click(screen.getAllByLabelText("boards.page.cardMenu")[0]);
  fireEvent.click(await screen.findByText("boards.page.refreshCard"));
  await screen.findByText("99");
  expect(refreshBoardCard).toHaveBeenCalledTimes(3);
  expect(refreshBoardCard).toHaveBeenLastCalledWith(
    "recipe-1",
    expect.any(AbortSignal),
  );
  expect(screen.getByText("20")).toBeInTheDocument();
});

it("expands a card into a modal view without duplicating region landmarks", async () => {
  renderBoard();
  await screen.findAllByText("1.23%");
  const cardCount = screen.getAllByRole("region").length;

  fireEvent.click(screen.getAllByLabelText("boards.page.expandCard")[0]);
  const dialog = await screen.findByRole("dialog");
  expect(dialog).toBeInTheDocument();
  expect(screen.getAllByRole("region")).toHaveLength(cardCount);
});

it("collapses and restores the top prompt bar for focus mode", async () => {
  renderBoard();
  await screen.findAllByText("1.23%");
  expect(screen.getByLabelText("boards.page.prompt")).toBeInTheDocument();

  fireEvent.click(screen.getByLabelText("boards.page.hidePrompt"));
  expect(screen.queryByLabelText("boards.page.prompt")).toBeNull();
  const restoreBtn = screen.getByText("boards.page.showPrompt");
  expect(restoreBtn).toBeInTheDocument();

  fireEvent.click(restoreBtn);
  expect(screen.getByLabelText("boards.page.prompt")).toBeInTheDocument();
});

it("duplicates the active board with a unique name and switches to the copy", async () => {
  renderBoard();
  await screen.findAllByText("1.23%");
  fireEvent.click(screen.getByLabelText("boards.page.boardMenu"));
  fireEvent.click(await screen.findByText("boards.page.duplicate"));

  await waitFor(() => {
    const saved = JSON.parse(localStorage.getItem(localStorage.key(0)!)!);
    expect(saved.boards).toHaveLength(2);
    expect(saved.activeId).toBe(saved.boards[1].id);
    expect(saved.boards[1].name).toContain("boards.page.copySuffix");
    expect(saved.boards[1].cards).toHaveLength(saved.boards[0].cards.length);
  });
});

it("resizes a card's width and height by dragging its corner handle and resets height on double-click", async () => {
  renderBoard();
  await screen.findAllByText("1.23%");
  const card = screen.getAllByRole("region")[0];
  const grid = card.parentElement!;
  vi.spyOn(card, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 300,
    bottom: 240,
    width: 300,
    height: 240,
    toJSON: () => ({}),
  });
  vi.spyOn(grid, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 900,
    bottom: 800,
    width: 900,
    height: 800,
    toJSON: () => ({}),
  });

  const handle = screen.getAllByLabelText("boards.page.resizeCard")[0];
  fireEvent(
    handle,
    new MouseEvent("pointerdown", {
      bubbles: true,
      button: 0,
      clientX: 300,
      clientY: 240,
    }),
  );
  fireEvent(
    window,
    new MouseEvent("pointermove", { clientX: 600, clientY: 400 }),
  );
  fireEvent(
    window,
    new MouseEvent("pointerup", { clientX: 600, clientY: 400 }),
  );

  const storedCard = () =>
    JSON.parse(localStorage.getItem(localStorage.key(0)!)!).boards[0].cards[0];
  await waitFor(() => {
    expect(storedCard().width).toBe(2);
    expect(storedCard().height).toBe(400);
  });
  expect(card).toHaveAttribute("data-sized", "true");

  fireEvent.doubleClick(handle);
  await waitFor(() => {
    expect(storedCard().height).toBeUndefined();
  });
});
