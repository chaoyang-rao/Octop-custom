import {
  fireEvent,
  render,
  screen,
  waitFor,
  cleanup,
} from "@testing-library/react";
import { it, expect, vi, afterEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import TurnActivity from "./TurnActivity";
import PendingConversations from "../../TaskQueue/PendingConversations";
import HitTest from "../../KnowledgeBases/HitTest";
import { estimate } from "../../Control/TokenUsage/UsageAnalysis";
import {
  activityApi,
  type CostLine,
  type Run,
} from "../../../api/modules/activity";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("offers recovery only for incomplete experts and never fires on render", async () => {
  const recover = vi
    .spyOn(activityApi, "recover")
    .mockResolvedValue({ answer: "ok" });
  vi.spyOn(activityApi, "run").mockResolvedValue({
    run_id: "r",
    revision: 3,
    outcome: "partial",
    reports: [
      { name: "Alice", state: "done", job_id: "a", agent_id: "alice" },
      { name: "Bob", state: "failed", job_id: "b", agent_id: "bob" },
    ],
    actions: ["summary", "member"],
    tokens: 123,
    retry_at: 0,
    started_at: 1700000000,
    tool_calls: 2,
    retry_count: 1,
    answer: "",
    failed_calls: 1,
    duplicate_calls: 0,
  } satisfies Run);
  render(
    <TurnActivity
      agent="host"
      thread="one"
      streaming={false}
      refresh={vi.fn()}
    />,
  );
  fireEvent.click(await screen.findByText("runReview.detail"));
  expect(await screen.findByText("Alice")).toBeTruthy();
  expect(screen.getAllByText("runReview.member")).toHaveLength(1);
  expect(screen.getByText("runReview.summary")).toBeTruthy();
  expect(recover).not.toHaveBeenCalled();
});

it("provides downloads and a confirmable restore only for a stored before-image", async () => {
  vi.spyOn(activityApi, "run").mockResolvedValue(null);
  vi.spyOn(activityApi, "versions").mockResolvedValue(
    ["created", "modified"].map((action, i) => ({
      version_id: action,
      path: "file" + i + ".xlsx",
      run_id: "r",
      action,
      byte_size: 4,
      has_before: i === 1,
      created_at: 1700000000,
    })),
  );
  render(
    <TurnActivity
      agent="agent"
      thread="thread"
      streaming={false}
      refresh={vi.fn()}
    />,
  );
  fireEvent.click(screen.getByText("runReview.files"));
  await screen.findByText("file1.xlsx");
  expect(screen.getAllByText("runReview.download")).toHaveLength(1);
  expect(screen.getAllByText("runReview.restore")).toHaveLength(1);
});

it("loads unfinished conversations on demand", async () => {
  const pending = vi.spyOn(activityApi, "pending").mockResolvedValue([
    {
      title: "unfinished",
      agent_id: "a",
      name: "one",
      thread_id: "b",
      outcome: "interrupted",
      started_at: 100,
    },
  ]);
  render(
    <MemoryRouter>
      <PendingConversations />
    </MemoryRouter>,
  );
  expect(pending).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("runReview.pendingList"));
  expect(await screen.findByText("unfinished")).toBeTruthy();
});

it("tests the current knowledge base and shows citation plus parent passage", async () => {
  const lookup = vi.spyOn(activityApi, "test").mockResolvedValue([
    {
      document_id: "doc",
      filename: "guide.md",
      ordinal: 3,
      passage: "context and rules",
      matched: "rules",
      vector_rank: 2,
      keyword_rank: 1,
      score: 0.9,
      reranked: true,
    },
  ]);
  render(<HitTest id="selected" configure={false} />);
  fireEvent.click(screen.getByText("runReview.search"));
  fireEvent.change(await screen.findByPlaceholderText("runReview.question"), {
    target: { value: " ABC-1 " },
  });
  fireEvent.click(screen.getByText("runReview.lookup"));
  await waitFor(() => expect(lookup).toHaveBeenCalledWith("selected", "ABC-1"));
  expect(await screen.findByText("rules")).toBeTruthy();
  expect(screen.getByText("context and rules")).toBeTruthy();
});

it("does not charge cached reads twice or invent unknown prices", () => {
  const row = {
    input_tokens: 1_000_000,
    cache_read_tokens: 500000,
    output_tokens: 250000,
  } as CostLine;
  expect(estimate(row)).toBeUndefined();
  expect(estimate(row, { input: 2, output: 4, cache: 0.5 })).toBe(2.25);
});
