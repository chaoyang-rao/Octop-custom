import {
  trajectoryApi,
  type TrajectoryEvent,
} from "../../api/modules/trajectory";

interface ExecutionSource {
  taskId: string;
  agentId: string;
  threadId: string;
  startedAt: number;
  finishedAt: number;
}

function isTaskMessage(content: unknown, taskId: string): boolean {
  if (typeof content !== "string") return false;
  try {
    // The task brief is the first JSON packet; dependency results follow it.
    const brief: { source?: { task_id?: string } } | null = JSON.parse(
      content.split("\n\n", 1)[0],
    );
    return brief?.source?.task_id === taskId;
  } catch {
    return false;
  }
}

function tokenCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : undefined;
}

function summarizeTurn(events: TrajectoryEvent[], start: TrajectoryEvent) {
  const calls = new Set<string>();
  const tools = new Map<string, number>();
  let usage: TrajectoryEvent | undefined;

  for (const event of events) {
    if (event.turn_id !== start.turn_id || event.seq < start.seq) continue;
    if (event.kind === "tool") {
      const { call_id: callId, name } = event.payload;
      const id = typeof callId === "string" && callId ? callId : event.event_id;
      if (calls.has(id)) continue;
      calls.add(id);
      if (typeof name === "string" && name.trim()) {
        tools.set(name, (tools.get(name) ?? 0) + 1);
      }
    }
    // The trajectory recorder attaches total turn usage to the final assistant event.
    if (
      event.kind === "assistant" &&
      (!usage || event.seq > usage.seq) &&
      (tokenCount(event.payload.input_tokens) !== undefined ||
        tokenCount(event.payload.output_tokens) !== undefined ||
        tokenCount(event.payload.cache_read_tokens) !== undefined)
    ) {
      usage = event;
    }
  }

  const input = tokenCount(usage?.payload.input_tokens);
  const cacheRead = tokenCount(usage?.payload.cache_read_tokens);
  const cacheRatio =
    input && cacheRead !== undefined && cacheRead <= input
      ? cacheRead / input
      : undefined;
  return {
    toolCount: calls.size,
    tools: [...tools].map(([name, count]) => ({ name, count })),
    input,
    output: tokenCount(usage?.payload.output_tokens),
    cacheRead,
    cacheRatio,
  };
}

export type TaskExecutionStats = ReturnType<typeof summarizeTurn>;

/** Read only the turn anchored to this task's latest recorded attempt. */
export async function loadTaskExecutionStats({
  taskId,
  agentId,
  threadId,
  startedAt,
  finishedAt,
}: ExecutionSource): Promise<TaskExecutionStats | null> {
  const events: TrajectoryEvent[] = [];
  let beforeSeq: number | undefined;
  for (let pageIndex = 0; pageIndex < 4; pageIndex++) {
    const page = await trajectoryApi.history(agentId, threadId, {
      limit: 200,
      beforeSeq,
      kinds: ["user", "assistant", "tool"],
    });
    const withinAttempt = page.events.filter(
      (event) => event.ts >= startedAt && event.ts < finishedAt + 1,
    );
    events.push(...withinAttempt);
    const candidates = withinAttempt
      .filter((event) => event.kind === "user" && event.turn_id)
      .sort((a, b) => b.seq - a.seq);
    for (const candidate of candidates) {
      const user = await trajectoryApi.event(
        agentId,
        threadId,
        candidate.event_id,
      );
      if (isTaskMessage(user.payload.content, taskId)) {
        return summarizeTurn(events, candidate);
      }
    }
    if (
      !page.has_more ||
      page.next_before_seq == null ||
      page.events.some((event) => event.ts < startedAt)
    )
      break;
    beforeSeq = page.next_before_seq;
  }
  return null;
}
