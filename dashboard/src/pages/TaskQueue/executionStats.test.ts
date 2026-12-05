import { beforeEach, expect, it, vi } from "vitest";
import {
  trajectoryApi,
  type TrajectoryEvent,
} from "../../api/modules/trajectory";
import { loadTaskExecutionStats } from "./executionStats";

vi.mock("../../api/modules/trajectory", () => ({
  trajectoryApi: { history: vi.fn(), event: vi.fn() },
}));

const api = vi.mocked(trajectoryApi);
const source = {
  taskId: "task",
  agentId: "agent",
  threadId: "thread",
  startedAt: 100,
  finishedAt: 120,
};

function event(
  seq: number,
  kind: TrajectoryEvent["kind"],
  payload: Record<string, unknown> = {},
  options: Partial<TrajectoryEvent> = {},
): TrajectoryEvent {
  return {
    seq,
    event_id: String(seq),
    thread_id: "thread",
    agent_id: "agent",
    turn_id: "this-attempt",
    ts: 110,
    kind,
    request_seq: null,
    summary: "",
    is_error: false,
    payload,
    ...options,
  };
}

beforeEach(() => vi.resetAllMocks());

it("uses the anchored task turn across pages and excludes other chat and prior attempts", async () => {
  const anchor = event(3, "user");
  const manual = event(9, "user", {}, { turn_id: "manual" });
  api.history
    .mockResolvedValueOnce({
      thread_id: "thread",
      events: [
        event(6, "tool", { call_id: "a", name: "lookup" }),
        event(7, "tool", { call_id: "b", name: "lookup" }),
        event(8, "assistant", {
          input_tokens: 120,
          cache_read_tokens: 90,
          output_tokens: 15,
        }),
        manual,
        event(
          10,
          "tool",
          { call_id: "manual-tool", name: "manual" },
          { turn_id: "manual" },
        ),
        event(
          11,
          "assistant",
          { input_tokens: 4000, cache_read_tokens: 3000 },
          { turn_id: "manual" },
        ),
      ],
      next_before_seq: 6,
      has_more: true,
    })
    .mockResolvedValueOnce({
      thread_id: "thread",
      events: [
        event(1, "user", {}, { turn_id: "previous", ts: 90 }),
        event(
          2,
          "tool",
          { call_id: "old", name: "unrelated" },
          { turn_id: "previous", ts: 91 },
        ),
        anchor,
        event(4, "tool", { call_id: "a", name: "lookup" }),
        event(5, "assistant", {
          input_tokens: 25,
          cache_read_tokens: 20,
          output_tokens: 1,
        }),
      ],
      next_before_seq: null,
      has_more: false,
    });
  api.event
    .mockResolvedValueOnce({ ...manual, payload: { content: "Manual query" } })
    .mockResolvedValueOnce({
      ...anchor,
      payload: {
        content: '{"source":{"task_id":"task"}}\n\nDependency result',
      },
    });

  await expect(loadTaskExecutionStats(source)).resolves.toEqual({
    toolCount: 2,
    tools: [{ name: "lookup", count: 2 }],
    input: 120,
    output: 15,
    cacheRead: 90,
    cacheRatio: 0.75,
  });
  expect(api.event.mock.calls.map((call) => call[2])).toEqual(["9", "3"]);
});

it("does not report totals from a conversation with no matching execution", async () => {
  const other = event(1, "user");
  api.history.mockResolvedValueOnce({
    thread_id: "thread",
    events: [
      other,
      event(2, "assistant", { input_tokens: 90, cache_read_tokens: 60 }),
    ],
    next_before_seq: null,
    has_more: false,
  });
  api.event.mockResolvedValueOnce({
    ...other,
    payload: { content: '{"source":{"task_id":"different-task"}}' },
  });

  await expect(loadTaskExecutionStats(source)).resolves.toBeNull();
});
