import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import { afterEach, beforeEach, it, expect, vi } from "vitest";
import {
  askBoard,
  generateWidget,
  previewBoard,
} from "../../api/modules/boards";
import { saveBlobAsFile } from "../../utils/saveBlobAsFile";
import SmartCard from "./SmartCard";
import SmartEditor from "./SmartEditor";
import AskData from "./AskData";
import type { Board, BoardCard, BoardTable } from "./types";

vi.mock("../../api/modules/boards", () => ({
  askBoard: vi.fn(),
  generateWidget: vi.fn(),
  previewBoard: vi.fn(),
}));
vi.mock("../../utils/saveBlobAsFile", () => ({ saveBlobAsFile: vi.fn() }));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));
const source: BoardCard = {
  id: "a",
  type: "table",
  metrics: [],
  width: 3,
  title: "Data",
  recipe: "sealed",
};
const table: BoardTable = {
  id: "a",
  title: "Data",
  source: "Inspection",
  scope: "Monday",
  fetchedAt: "2026-11-02T12:14:00Z",
  warnings: [],
  columns: ["Stage", "Quantity"],
  rows: [
    ["Review", 12],
    ["Inspection", 0],
  ],
};
const analysis: BoardCard = {
  id: "b",
  title: "Summary",
  metrics: [],
  width: 1,
  type: "analysis",
  smart: { sourceIds: ["a"], prompt: "What changed?" },
};
const board: Board = {
  id: "1",
  name: "Today",
  cards: [source, analysis],
  refreshMinutes: 0,
};
const props = {
  board,
  card: analysis,
  datasets: { a: table },
  onRefresh: vi.fn(),
  onJump: vi.fn(),
  loading: false,
};
const editor = {
  board,
  datasets: props.datasets,
  onSave: vi.fn(),
  onCancel: vi.fn(),
};
const point = {
  field: "Quantity",
  value: 0,
  cardId: "a",
  row: { Stage: "Inspection", Quantity: 0 },
};
beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  vi.mocked(askBoard).mockResolvedValue({
    answer: "Checked",
    warnings: ["Partial evidence"],
  });
  vi.mocked(generateWidget).mockResolvedValue({
    title: "Flow",
    layout: "stack",
    blocks: [
      {
        kind: "flow",
        label: "Stage",
        value: "Quantity",
        aggregate: "none",
        order: "source",
        color: "brand",
      },
    ],
  });
  return () => void styles.mockRestore();
});
afterEach(() => {
  vi.clearAllMocks();
});

it("reveals a manual analysis only for the exact input data", async () => {
  const { rerender } = render(
    <App>
      <SmartCard {...props} />
    </App>,
  );
  expect(askBoard).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("boards.smart.run"));
  expect(await screen.findByText("Checked")).toBeVisible();
  expect(screen.getByText("Partial evidence")).toBeVisible();
  expect(askBoard).toHaveBeenCalledWith(
    "What changed?",
    [table],
    expect.any(AbortSignal),
  );
  rerender(
    <App>
      <SmartCard {...props} datasets={{ a: { ...table, scope: "Tuesday" } }} />
    </App>,
  );
  expect(screen.queryByText("Checked")).toBeNull();
  rerender(
    <App>
      <SmartCard {...props} datasets={{}} />
    </App>,
  );
  expect(screen.getByText("boards.smart.unavailable")).toBeVisible();
  expect(screen.queryByText("boards.smart.run")).toBeNull();
});

it("aborts a pending analysis on lost source access, ignoring its late result", async () => {
  let finish!: (reply: Awaited<ReturnType<typeof askBoard>>) => void;
  vi.mocked(askBoard).mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const { rerender } = render(
    <App>
      <SmartCard {...props} />
    </App>,
  );
  fireEvent.click(screen.getByText("boards.smart.run"));
  rerender(
    <App>
      <SmartCard {...props} datasets={{}} />
    </App>,
  );
  expect(vi.mocked(askBoard).mock.calls[0][2].aborted).toBe(true);
  await act(async () => finish({ answer: "Stale", warnings: [] }));
  expect(screen.queryByText("Stale")).toBeNull();
});

it("runs automatic analysis once per visible revision", async () => {
  const card = { ...analysis, smart: { ...analysis.smart!, auto: true } };
  const { rerender } = render(
    <App>
      <SmartCard {...props} card={card} />
    </App>,
  );
  await screen.findByText("Checked");
  rerender(
    <App>
      <SmartCard {...props} card={card} datasets={{ a: { ...table } }} />
    </App>,
  );
  expect(askBoard).toHaveBeenCalledTimes(1);
  rerender(
    <App>
      <SmartCard
        {...props}
        card={card}
        datasets={{ a: { ...table, scope: "Other" } }}
      />
    </App>,
  );
  expect(screen.queryByText("Checked")).toBeNull();
  await waitFor(() => expect(askBoard).toHaveBeenCalledTimes(2));
});

it("applies the selected point to follow-ups and asks for additional reads only on explicit opt-in", async () => {
  const onLink = vi.fn(),
    onPin = vi.fn();
  render(
    <App>
      <AskData
        point={point}
        board={board}
        datasets={props.datasets}
        onClose={vi.fn()}
        onLink={onLink}
        onPin={onPin}
      />
    </App>,
  );
  const input = screen.getByLabelText("boards.smart.question");
  const send = () => fireEvent.click(screen.getByText("boards.smart.send"));
  fireEvent.change(input, { target: { value: "explain" } });
  send();
  await screen.findByText("Checked");
  expect(askBoard).toHaveBeenCalledWith(
    "explain",
    [table],
    expect.any(AbortSignal),
    point,
    [],
    false,
  );
  fireEvent.click(screen.getByText("boards.smart.lookup"));
  fireEvent.change(input, { target: { value: "investigate further" } });
  send();
  await waitFor(() => expect(askBoard).toHaveBeenCalledTimes(2));
  const call = vi.mocked(askBoard).mock.calls[1];
  expect(call[4]?.map((turn) => turn.text)).toEqual(["explain", "Checked"]);
  expect(call[5]).toBe(true);
  await waitFor(() =>
    expect(screen.getByLabelText("boards.smart.lookup")).not.toBeChecked(),
  );
  fireEvent.click(screen.getByText("boards.smart.link"));
  expect(onLink).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByText("boards.smart.pin"));
  expect(onPin).toHaveBeenCalledWith("a", "investigate further");
});

it.each(["refresh", "jump", "csv", "report"] as const)(
  "dispatches only the selected %s action",
  async (action) => {
    const card: BoardCard = {
      ...analysis,
      type: "action",
      smart: { ...analysis.smart!, action, targetId: "a" },
    };
    const data = {
      ...table,
      rows: [
        ['=HYPERLINK("link")', -2],
        ["User, Note", 0],
      ],
    };
    render(
      <App>
        <SmartCard {...props} card={card} datasets={{ a: data }} />
      </App>,
    );
    fireEvent.click(screen.getByText("Summary"));
    expect(props.onJump).toHaveBeenCalledTimes(Number(action === "jump"));
    expect(props.onRefresh).toHaveBeenCalledTimes(Number(action === "refresh"));
    expect(askBoard).toHaveBeenCalledTimes(Number(action === "report"));
    expect(saveBlobAsFile).toHaveBeenCalledTimes(Number(action === "csv"));
    if (action === "report") await screen.findByText("Checked");
    if (action === "csv") {
      const [blob, filename] = vi.mocked(saveBlobAsFile).mock.calls[0];
      expect(filename).toBe("Summary.csv");
      const exported = await new Promise<string>((resolve) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.readAsText(blob);
      });
      expect(exported).toContain(`"'=HYPERLINK(""link"")",-2`);
      expect(exported).toContain('"User, Note",0');
    }
  },
);

it("saves a linked widget with its definition and no data rows", async () => {
  render(
    <App>
      <SmartEditor {...editor} kind="widget" initialPrompt="show stages" />
    </App>,
  );
  fireEvent.click(screen.getByText("boards.smart.preview"));
  await screen.findByText("Flow");
  fireEvent.click(screen.getByText("boards.page.save"));
  const saved = editor.onSave.mock.calls[0][0];
  expect(saved.smart.sourceIds).toEqual(["a"]);
  expect(saved.smart.spec.title).toEqual("Flow");
  expect(saved.recipe).toBeUndefined();
  expect(JSON.stringify(saved)).not.toContain("Review");
});

it("saves an MCP widget only after a real preview, without storing the response rows", async () => {
  vi.mocked(previewBoard).mockResolvedValue({
    name: "Custom",
    refreshMinutes: 30,
    warnings: [],
    cards: [
      {
        title: "Stages",
        source: table.source,
        tool: "inspect",
        type: "table",
        scope: "Yesterday",
        recipe: "signed-only",
        fetched_at: table.fetchedAt,
        columns: table.columns,
        rows: table.rows,
        truncated: false,
      },
    ],
  });
  render(
    <App>
      <SmartEditor
        {...editor}
        kind="widget"
        board={{ ...board, cards: [] }}
        datasets={{}}
        initialPrompt="query yesterday's inspections"
      />
    </App>,
  );
  expect(screen.getByText("boards.page.save").closest("button")).toBeDisabled();
  fireEvent.click(screen.getByText("boards.smart.preview"));
  await screen.findByText("Flow");
  fireEvent.click(screen.getByText("boards.page.save"));
  const saved = editor.onSave.mock.calls[0][0];
  expect(saved.recipe).toBe("signed-only");
  expect(saved.smart.sourceIds).toEqual([]);
  expect(JSON.stringify(saved)).not.toContain("Review");
});

it("defaults new action cards to csv and omits duplicate report/refresh options while preserving legacy edits", async () => {
  const { unmount } = render(
    <App>
      <SmartEditor {...editor} kind="action" />
    </App>,
  );
  fireEvent.click(screen.getByText("boards.page.save"));
  expect(editor.onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      type: "action",
      smart: expect.objectContaining({ action: "csv" }),
    }),
  );
  expect(screen.queryByText("boards.smart.report")).toBeNull();
  expect(screen.queryByText("boards.smart.refresh")).toBeNull();
  unmount();
  editor.onSave.mockClear();

  const legacyReport: BoardCard = {
    ...analysis,
    id: "legacy",
    type: "action",
    smart: { sourceIds: ["a"], prompt: "Weekly brief", action: "report" },
  };
  render(
    <App>
      <SmartEditor {...editor} kind="action" card={legacyReport} />
    </App>,
  );
  fireEvent.click(screen.getByText("boards.page.save"));
  expect(editor.onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      id: "legacy",
      smart: expect.objectContaining({
        action: "report",
        prompt: "Weekly brief",
      }),
    }),
  );
});
