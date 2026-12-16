import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import { StrictMode } from "react";
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import {
  generatePageCode,
  previewBoard,
  refreshBoardCard,
} from "../../api/modules/boards";
import BoardPageStudio from "./BoardPageStudio";
import type { Board, BoardCard, BoardTable } from "./types";
import type { PageDraft } from "./pageModel";

vi.mock("../../api/modules/boards", () => ({
  generatePageCode: vi.fn(),
  previewBoard: vi.fn(),
  refreshBoardCard: vi.fn(),
}));
vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));
vi.mock("../../components/monaco", () => ({
  default: ({
    value,
    onChange,
    options,
  }: {
    value: string;
    onChange: (v: string) => void;
    options: { ariaLabel: string; readOnly: boolean };
  }) => (
    <textarea
      aria-label={options.ariaLabel}
      value={value}
      readOnly={options.readOnly}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));
vi.mock("./BoardPageRuntime", () => ({
  default: ({
    code,
    tables,
    onReady,
  }: {
    code: string;
    tables: Record<string, BoardTable>;
    onReady: (error: string | null, diagnostic?: string) => void;
  }) => (
    <div>
      <span>{code}</span>
      <output>
        {Object.entries(tables)
          .map(([k, v]) => k + ":" + v.id)
          .join(" ") || "empty data"}
      </output>
      <button onClick={() => onReady(null)}>paint</button>
      <button
        onClick={() => onReady("hidden internal row", "runtime:TypeError:4")}
      >
        fail
      </button>
    </div>
  ),
}));

const dataCard = (id: string): BoardCard => ({
  id,
  title: "Card " + id,
  recipe: "sealed-" + id,
  width: 3,
  type: "table",
  metrics: [],
});
const table = (id: string): BoardTable => ({
  id,
  title: "Card " + id,
  source: "Source " + id,
  scope: "last week",
  fetchedAt: "2026-12-08T11:00:00Z",
  columns: ["date", "count"],
  rows: [["2026-12-07", 145]],
  warnings: [],
});
const board: Board = {
  id: "stats",
  name: "Stats",
  cards: [
    dataCard("one"),
    {
      id: "n",
      title: "Note",
      type: "note",
      note: "private",
      metrics: [],
      width: 1,
    },
    dataCard("two"),
  ],
  refreshMinutes: 30,
};
const datasets = { one: table("one"), two: table("two") };
const generated = {
  title: "Operations",
  code: "function render(){return 'generated'}",
};
const edited = {
  title: "Revised",
  code: "function render(){return 'updated'}",
};
const live = (id: string) => ({
  ...table(id),
  fetched_at: "2026-12-09T11:00:00Z",
  type: "table" as const,
  recipe: "new-" + id,
  tool: "get_report",
});
const cards = [live("a"), live("b")];
const onSave = vi.fn((_draft: PageDraft, _copy: boolean) => true);
const onClose = vi.fn();
const common = {
  board,
  datasets,
  loading: false,
  editing: false,
  onSave,
  onClose,
};
function mount(props: Partial<typeof common & { initialPrompt: string }> = {}) {
  return render(
    <StrictMode>
      <App>
        <BoardPageStudio {...common} {...props} />
      </App>
    </StrictMode>,
  );
}
const control = (id: string) => screen.getByText("boards.studio." + id);
const click = (id: string) => fireEvent.click(control(id));
const save = () => control("save").closest("button");
beforeEach(() => {
  const original = window.getComputedStyle;
  const style = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => original(el));
  vi.mocked(generatePageCode).mockResolvedValue(generated);
  vi.mocked(previewBoard).mockResolvedValue({
    name: "MCP",
    cards,
    refreshMinutes: 5,
    warnings: [],
  });
  return () => void style.mockRestore();
});
afterEach(() => {
  vi.clearAllMocks();
});

it("generates a whole page from selected tables in source order and saves after a matching paint only", async () => {
  mount({ initialPrompt: "Rearrange my tables" });
  expect(generatePageCode).not.toHaveBeenCalled();
  expect(screen.queryByText("Note")).toBeNull();
  expect(save()).toBeDisabled();
  click("generating");
  await screen.findByText("t1:one t2:two");
  expect(generatePageCode).toHaveBeenCalledExactlyOnceWith(
    "Rearrange my tables",
    { t1: datasets.one, t2: datasets.two },
    expect.any(AbortSignal),
    undefined,
    undefined,
  );
  expect(save()).toBeDisabled();
  fireEvent.click(screen.getByText("paint"));
  expect(save()).toBeEnabled();
  fireEvent.click(screen.getAllByRole("checkbox")[0]);
  expect(save()).toBeDisabled();
  click("run");
  expect(screen.getByText("t1:two")).toBeInTheDocument();
  fireEvent.click(screen.getByText("paint"));
  fireEvent.change(screen.getByLabelText("boards.studio.name"), {
    target: { value: "Team briefing" },
  });
  expect(save()).toBeDisabled();
  fireEvent.click(screen.getByText("paint"));
  click("save");
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      cards: [board.cards[2]],
      code: generated.code,
      name: "Team briefing",
    }),
    false,
  );
  expect(JSON.stringify(onSave.mock.calls)).not.toMatch(
    /private|2026-12-07|145/,
  );
  expect(onClose).toHaveBeenCalledOnce();
});

it("runs one multi-table MCP plan and reuses it for revisions until the query is explicitly replaced", async () => {
  mount({ initialPrompt: "MCP production report" });
  click("generating");
  await screen.findByText("paint");
  fireEvent.click(screen.getByText("paint"));
  expect(generatePageCode).toHaveBeenCalledOnce();
  expect(Object.keys(vi.mocked(generatePageCode).mock.calls[0][1])).toEqual([
    "t1",
    "t2",
  ]);
  vi.mocked(generatePageCode).mockResolvedValueOnce(edited);
  fireEvent.change(screen.getByLabelText("boards.studio.input"), {
    target: { value: "Change colors" },
  });
  click("revise");
  await screen.findByText(edited.code);
  expect(vi.mocked(generatePageCode).mock.calls[1][3]).toBe(generated.code);
  expect(previewBoard).toHaveBeenCalledOnce();
  click("previous");
  expect(screen.getByText(generated.code)).toBeInTheDocument();
  fireEvent.click(screen.getByText("paint"));
  vi.mocked(previewBoard).mockResolvedValueOnce({
    name: "New",
    cards: [live("c")],
    refreshMinutes: 60,
    warnings: [],
  });
  click("replace");
  await waitFor(() => expect(screen.getByText(/Card c/)).toBeInTheDocument());
  expect(previewBoard).toHaveBeenCalledTimes(2);
  expect(save()).toBeDisabled();
  click("run");
  fireEvent.click(screen.getByText("paint"));
  click("save");
  expect(onSave.mock.calls[0][0].cards.map((c) => c.recipe)).toEqual(["new-c"]);
  expect(JSON.stringify(onSave.mock.calls)).not.toContain("2026-12-07");
});

it("edits or copies an existing page, keeps the original intact, and passes only a safe error code to repair", async () => {
  const existing = {
    ...board,
    cards: [dataCard("one")],
    page: { code: edited.code, prompt: "Keep weekly totals" },
  };
  mount({ board: existing, editing: true });
  expect(screen.getByText("t1:one")).toBeInTheDocument();
  fireEvent.click(screen.getByText("fail"));
  expect(control("apply").closest("button")).toBeDisabled();
  fireEvent.click(screen.getByText("boards.code.fix"));
  await screen.findByText(generated.code);
  expect(generatePageCode).toHaveBeenCalledExactlyOnceWith(
    "Keep weekly totals",
    { t1: datasets.one },
    expect.any(AbortSignal),
    edited.code,
    "runtime:TypeError:4",
  );
  fireEvent.click(screen.getByText("paint"));
  click("copy");
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ cards: existing.cards, code: generated.code }),
    true,
  );
  expect(existing.page.code).toBe(edited.code);
  expect(previewBoard).not.toHaveBeenCalled();
});

it("supports manual Javascript on a blank page and invalidates a previous preview after an edit", async () => {
  mount();
  click("blank");
  click("source");
  const input = await screen.findByLabelText("boards.studio.sourceCode");
  fireEvent.change(input, { target: { value: generated.code } });
  click("run");
  expect(screen.getByText("empty data")).toBeInTheDocument();
  fireEvent.click(screen.getByText("paint"));
  expect(save()).toBeEnabled();
  click("source");
  fireEvent.change(await screen.findByLabelText("boards.studio.sourceCode"), {
    target: { value: edited.code },
  });
  expect(save()).toBeDisabled();
  click("run");
  fireEvent.click(screen.getByText("paint"));
  click("save");
  expect(onSave.mock.calls[0][0]).toMatchObject({
    cards: [],
    code: edited.code,
  });
  expect(generatePageCode).not.toHaveBeenCalled();
});

it("keeps generation alive in the background but drops result rows until reauthorized reads complete", async () => {
  let done!: (r: typeof generated) => void;
  vi.mocked(generatePageCode).mockImplementationOnce(
    () =>
      new Promise((res) => {
        done = res;
      }),
  );
  mount({ initialPrompt: "Fetch data from MCP" });
  click("generating");
  await waitFor(() => expect(generatePageCode).toHaveBeenCalledOnce());
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  expect(vi.mocked(generatePageCode).mock.calls[0][2].aborted).toBe(false);
  await act(async () => done(generated));
  hidden.mockRestore();
  fireEvent(document, new Event("visibilitychange"));
  expect(save()).toBeDisabled();
  expect(screen.queryByText("paint")).toBeNull();
  vi.mocked(refreshBoardCard)
    .mockResolvedValueOnce(cards[0])
    .mockResolvedValueOnce(cards[1]);
  click("restore");
  await screen.findByText("paint");
  fireEvent.click(screen.getByText("paint"));
  expect(refreshBoardCard).toHaveBeenCalledTimes(2);
  expect(previewBoard).toHaveBeenCalledOnce();
  expect(save()).toBeEnabled();
});
