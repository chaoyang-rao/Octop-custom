import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  generateWidgetCode,
  previewBoard,
  refreshBoardCard,
} from "../../api/modules/boards";
import SmartEditor from "./SmartEditor";
import type { Board, BoardCard, BoardTable } from "./types";

vi.mock("../../api/modules/boards", () => ({
  generateWidgetCode: vi.fn(),
  previewBoard: vi.fn(),
  refreshBoardCard: vi.fn(),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));
vi.mock("../../components/monaco", () => ({
  default: ({
    value,
    onChange,
    options,
  }: {
    value: string;
    onChange: (s: string) => void;
    options: { ariaLabel: string; readOnly: boolean };
  }) => (
    <textarea
      aria-label={options.ariaLabel}
      disabled={options.readOnly}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));
vi.mock("./CodeWidget", () => ({
  default: ({
    code,
    table,
    onReady,
  }: {
    code: string;
    table: BoardTable;
    onReady: (error: string | null, diagnostic?: string) => void;
  }) => (
    <div>
      <span>{table.source}</span>
      <span>{code}</span>
      <button type="button" onClick={() => onReady(null)}>
        succeeded
      </button>
      <button
        type="button"
        onClick={() => onReady("unsafe row: inspection", "runtime:TypeError:2")}
      >
        failed
      </button>
    </div>
  ),
}));
const table: BoardTable = {
  id: "td",
  title: "Data",
  source: "Inspection",
  scope: "last week",
  columns: ["Stage", "Count"],
  rows: [["Review", 457]],
  fetchedAt: "2026-12-14T00:00:00Z",
  warnings: [],
};
const source: BoardCard = {
  id: "td",
  metrics: [],
  width: 2,
  title: "Data",
  type: "table",
  recipe: "sealed",
};
const board: Board = {
  id: "1",
  name: "My board",
  cards: [source],
  refreshMinutes: 15,
};
const onSave = vi.fn();
const options = {
  board,
  kind: "widget" as const,
  datasets: { td: table },
  onSave,
  onCancel: vi.fn(),
};
const draft = { title: "New widget", code: "function render(){return 'OK'}" };
const second = {
  title: "New chart",
  code: "function render(){return 'Modified'}",
};
const mcp = {
  name: "Data",
  refreshMinutes: 0,
  warnings: [],
  cards: [
    {
      ...table,
      type: "table" as const,
      recipe: "ref77",
      tool: "inspect",
      fetched_at: table.fetchedAt,
      truncated: false,
    },
  ],
};
beforeEach(() => {
  const original = window.getComputedStyle;
  const style = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => original(el));
  vi.mocked(generateWidgetCode).mockResolvedValue(draft);
  vi.mocked(previewBoard).mockResolvedValue(mcp);
  return () => void style.mockRestore();
});
afterEach(() => vi.clearAllMocks());
const save = () => screen.getByText("boards.page.save").closest("button");
const press = (s: string) =>
  fireEvent.click(screen.getByText("boards.code." + s));
const accept = () => fireEvent.click(screen.getByText("succeeded"));
const field = () => screen.findByLabelText("boards.code.sourceCode");

it("lets a linked widget run manually, never saves before preview or after edits, and ignores revoked data", async () => {
  const view = render(
    <App>
      <SmartEditor {...options} />
    </App>,
  );
  expect(screen.getByText("boards.smart.preview")).toBeInTheDocument();
  press("mode");
  const sourceField = await field();
  fireEvent.change(sourceField, { target: { value: draft.code } });
  expect(save()).toBeDisabled();
  press("run");
  expect(save()).toBeDisabled();
  accept();
  expect(save()).toBeEnabled();
  fireEvent.change(sourceField, { target: { value: second.code } });
  expect(save()).toBeDisabled();
  press("run");
  accept();
  fireEvent.click(save()!);
  expect(onSave.mock.calls[0][0]).toMatchObject({
    type: "widget",
    smart: { code: second.code, sourceIds: ["td"] },
  });
  expect(onSave.mock.calls[0][0].smart.spec).toBeUndefined();
  expect(JSON.stringify(onSave.mock.calls[0][0])).not.toContain("457");
  expect(generateWidgetCode).not.toHaveBeenCalled();
  view.rerender(
    <App>
      <SmartEditor {...options} datasets={{}} />
    </App>,
  );
  expect(save()).toBeDisabled();
  expect(screen.queryByText("succeeded")).toBeNull();
});
it("starts a chat handoff without generating until requested, repairs with a safe diagnostic, then restores the previous draft", async () => {
  render(
    <App>
      <SmartEditor
        {...options}
        initialCodeMode
        initialPrompt="Draw the stages"
      />
    </App>,
  );
  const sourceField = await field();
  expect(screen.getByLabelText("boards.code.prompt")).toHaveValue(
    "Draw the stages",
  );
  expect(generateWidgetCode).not.toHaveBeenCalled();
  press("write");
  await screen.findByText("succeeded");
  fireEvent.click(screen.getByText("failed"));
  expect(save()).toBeDisabled();
  expect(screen.getByText("boards.code.line")).toBeInTheDocument();
  vi.mocked(generateWidgetCode).mockResolvedValueOnce(second);
  press("fix");
  await waitFor(() => expect(sourceField).toHaveValue(second.code));
  expect(generateWidgetCode).toHaveBeenLastCalledWith(
    "Draw the stages",
    table,
    expect.any(AbortSignal),
    draft.code,
    "runtime:TypeError:2",
  );
  accept();
  expect(save()).toBeEnabled();
  press("previous");
  expect(save()).toBeDisabled();
  expect(sourceField).toHaveValue(draft.code);
});
it("reuses an existing MCP recipe for styling; replacing its query requires re-running the code", async () => {
  const card: BoardCard = {
    ...source,
    type: "widget",
    smart: { prompt: "show active", sourceIds: [], code: draft.code },
  };
  render(
    <App>
      <SmartEditor
        {...options}
        card={card}
        board={{ ...board, cards: [card] }}
      />
    </App>,
  );
  await field();
  expect(screen.getByText("succeeded")).toBeInTheDocument();
  vi.mocked(generateWidgetCode).mockResolvedValueOnce(second);
  press("rewrite");
  await screen.findByText("succeeded");
  expect(await field()).toHaveValue(second.code);
  expect(previewBoard).not.toHaveBeenCalled();
  expect(refreshBoardCard).not.toHaveBeenCalled();
  accept();
  fireEvent.click(save()!);
  expect(onSave.mock.calls[0][0].recipe).toBe("sealed");
  press("requery");
  await waitFor(() => expect(previewBoard).toHaveBeenCalledTimes(1));
  expect(save()).toBeDisabled();
  press("run");
  accept();
  fireEvent.click(save()!);
  expect(onSave.mock.calls[1][0].recipe).toBe("ref77");
  expect(vi.mocked(generateWidgetCode)).toHaveBeenCalledTimes(1);
});
it("uses a single live query for a new standalone widget, reusing the table on a follow-up rewrite", async () => {
  render(
    <App>
      <SmartEditor
        {...options}
        board={{ ...board, cards: [] }}
        datasets={{}}
        initialCodeMode
        initialPrompt="Read daily figures and draw an area chart"
      />
    </App>,
  );
  await field();
  press("write");
  await screen.findByText("succeeded");
  accept();
  expect(previewBoard).toHaveBeenCalledOnce();
  vi.mocked(generateWidgetCode).mockResolvedValueOnce(second);
  fireEvent.change(screen.getByLabelText("boards.code.prompt"), {
    target: { value: "Use green edges" },
  });
  press("rewrite");
  await screen.findByText("succeeded");
  expect(await field()).toHaveValue(second.code);
  accept();
  fireEvent.click(save()!);
  expect(previewBoard).toHaveBeenCalledOnce();
  expect(onSave.mock.calls[0][0].smart.code).toBe(second.code);
  expect(onSave.mock.calls[0][0].recipe).toBe("ref77");
  expect(JSON.stringify(onSave.mock.calls[0][0])).not.toContain("Review");
});
it("cancels generation and discards late replies", async () => {
  let finish!: (v: typeof draft) => void;
  vi.mocked(generateWidgetCode).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  render(
    <App>
      <SmartEditor {...options} initialCodeMode initialPrompt="New chart" />
    </App>,
  );
  await field();
  press("write");
  press("stop");
  expect(vi.mocked(generateWidgetCode).mock.calls[0][2].aborted).toBe(true);
  await act(async () => finish(draft));
  expect(await field()).toHaveValue("");
  expect(save()).toBeDisabled();
});
