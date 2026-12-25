import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { ChatWake } from "./ChatWake";
import { VoiceComposerContext, type VoiceComposer } from "./voiceComposer";
import * as chatStore from "../../pages/Chat/hooks/chatStore";
import {
  octopThreadsApi,
  type OctopThread,
} from "../../api/modules/octopThreads";
import type { InputEvents } from "./VoiceStage";
import { localInput } from "./localInput";
vi.mock("./Particles", () => ({ Particles: () => null }));
vi.mock("./localInput", () => ({ localInput: vi.fn() }));
const speak = vi.hoisted(() => vi.fn());
vi.mock("../../context/VoiceOutputContext", () => ({
  useVoiceOutputContext: () => ({ speak, stop: vi.fn() }),
}));
const viewer = vi.hoisted(() => ({ id: 17, username: "owner" }));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => viewer,
}));
vi.mock("../../context/AgentContext", () => ({
  useAgent: () => ({
    activeAgentId: "other",
    agents: [
      { agent_id: "other", user_id: 17, name: "其他专家", state: "running" },
      {
        agent_id: "xiaotong",
        name: "小通",
        user_id: 17,
        state: "running",
        is_team_primary: true,
      },
    ],
  }),
}));
let events: InputEvents;
const composer: VoiceComposer = {
  owner: 17,
  agentId: "xiaotong",
  threadId: "current",
  occupied: false,
  recording: false,
};
async function open(current: VoiceComposer) {
  render(
    <VoiceComposerContext.Provider value={{ current }}>
      <ChatWake />
    </VoiceComposerContext.Provider>,
  );
  expect(screen.queryByRole("button", { name: "音色与转写" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "语音对话" }));
  await waitFor(() =>
    expect(screen.getByRole("dialog")).toHaveAttribute(
      "data-phase",
      "listening",
    ),
  );
}
beforeEach(() => {
  viewer.id = 17;
  speak.mockClear();
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
  vi.mocked(localInput).mockImplementation(async (_signal, input) => {
    events = input;
  });
  chatStore.setFocusedChatSession("other-thread");
  vi.spyOn(octopThreadsApi, "create").mockResolvedValue({
    thread_id: "personal",
    session_key: "private",
  });
  vi.spyOn(octopThreadsApi, "list").mockResolvedValue([
    { thread_id: "current", channel_type: "dashboard" } as OctopThread,
  ]);
  vi.spyOn(chatStore, "sendTurn").mockResolvedValue();
});
afterEach(() => {
  viewer.id = 17;
  vi.useRealTimers();
  vi.restoreAllMocks();
  chatStore.setFocusedChatSession(null);
  chatStore.removeSession("personal");
  chatStore.removeSession("current");
  localStorage.clear();
});
it("sends an unrelated page's voice turn only to Xiaotong, leaving the visible draft and focus in place", async () => {
  await open({ ...composer, agentId: "other", occupied: true });
  expect(octopThreadsApi.create).not.toHaveBeenCalled();
  await act(async () => events.text("记住这个业务词", true));
  expect(octopThreadsApi.create).toHaveBeenCalledWith("xiaotong");
  expect(vi.mocked(chatStore.sendTurn).mock.calls[0]?.slice(0, 3)).toEqual([
    "personal",
    "记住这个业务词",
    "xiaotong",
  ]);
  expect(chatStore.getFocusedChatSession()).toBe("other-thread");
  expect(chatStore.getSnapshot("personal").messages[0]?.role).toBe("user");
});
it("continues only the selected idle private thread and closes cleanly on a late turn", async () => {
  chatStore.setHistoryPage("current", [], { hasMore: false, nextOffset: 0 });
  await open(composer);
  await act(async () => events.text("上次提到的是什么", true));
  expect(vi.mocked(chatStore.sendTurn).mock.calls[0]?.[7]).toBe("current");
  expect(octopThreadsApi.create).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "结束对话" }));
  await act(async () => events.text("迟到的输入", true));
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});

it("can submit a follow-up in a new voice thread which already has local messages", async () => {
  await open({ ...composer, agentId: "other" });
  await act(async () => events.text("查昨天", true));
  const snapshot = chatStore.getSnapshot("personal");
  expect(snapshot.messages[0]?.content).toBe("查昨天");
  expect(snapshot.historyHydrated).toBe(false);
  act(() =>
    chatStore.setMessages("personal", [
      ...snapshot.messages,
      {
        role: "assistant",
        id: "answer-1",
        timestamp: Date.now(),
        content: "昨天有三单",
      },
    ]),
  );
  vi.mocked(octopThreadsApi.list).mockResolvedValue([
    { thread_id: "personal", channel_type: "dashboard" } as OctopThread,
  ]);
  await act(async () => events.text("查今天", true));
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(2);
  expect(vi.mocked(chatStore.sendTurn).mock.calls[1]?.slice(0, 3)).toEqual([
    "personal",
    "查今天",
    "xiaotong",
  ]);
  expect(octopThreadsApi.create).toHaveBeenCalledTimes(1);
});

it("reads a late persisted answer by the submitted user ID without resending", async () => {
  const history = vi
    .spyOn(octopThreadsApi, "history")
    .mockImplementation(async (_agent, thread) => {
      const user = chatStore.getSnapshot(thread).messages[0];
      return {
        thread_id: thread,
        messages: [
          { id: user.id, content: user.content, role: "user" },
          {
            id: "persisted",
            role: "assistant",
            content: "今日共五单",
            agent_id: "xiaotong",
          },
        ],
      };
    });
  await open({ ...composer, agentId: "other" });
  await act(async () => events.text("查今天", true));
  await waitFor(
    () => expect(speak).toHaveBeenCalledWith("persisted", "今日共五单"),
    { timeout: 1800 },
  );
  expect(history).toHaveBeenCalledTimes(1);
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});
it("never speaks a history row belonging to the preceding request", async () => {
  const history = vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
    thread_id: "personal",
    messages: [
      { id: "someone-else", content: "查今天", role: "user" },
      { id: "old", role: "assistant", content: "昨日的结果" },
    ],
  });
  await open({ ...composer, agentId: "other" });
  await act(async () => events.text("查今天", true));
  await waitFor(() => expect(history).toHaveBeenCalledTimes(1));
  expect(speak).not.toHaveBeenCalled();
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});

const running = {
  active: true,
  phase: "working" as const,
  total: 1,
  completed: 0,
  updated_at: 1,
};
const finished = {
  active: false,
  phase: "idle" as const,
  total: 1,
  completed: 1,
  updated_at: 2,
};
async function beginDelegation() {
  await open({ ...composer, agentId: "other" });
  vi.useFakeTimers();
  await act(async () => events.text("查昨天", true));
  const user = chatStore.getSnapshot("personal").messages[0];
  act(() => chatStore.setCollaboration("personal", running));
  return [
    { id: user.id, content: user.content, role: "user" },
    {
      id: "result",
      role: "assistant",
      content: "昨日完成三单",
      agent_id: "xiaotong",
    },
  ];
}
async function advance(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms));
}
it("waits for delegated work after socket loss and voices the final scoped reply exactly once", async () => {
  const messages = await beginDelegation();
  const read = vi
    .spyOn(octopThreadsApi, "history")
    .mockResolvedValueOnce({
      thread_id: "personal",
      collaboration: running,
      turn_active: false,
      messages,
    })
    .mockResolvedValueOnce({
      thread_id: "personal",
      collaboration: finished,
      turn_active: false,
      messages,
    });
  await advance(350);
  expect(speak).not.toHaveBeenCalled();
  await advance(4500);
  expect(speak).toHaveBeenCalledExactlyOnceWith("result", "昨日完成三单");
  expect(chatStore.getSnapshot("personal").collaboration?.active).toBe(false);
  expect(chatStore.getFocusedChatSession()).toBe("other-thread");
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
  await advance(5000);
  expect(read).toHaveBeenCalledTimes(2);
  vi.mocked(octopThreadsApi.list).mockResolvedValue([
    { thread_id: "personal", channel_type: "dashboard" } as OctopThread,
  ]);
  await act(async () => events.text("那今天呢", true));
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(2);
});
it("does not poll live sockets and stops checking on hangup", async () => {
  await beginDelegation();
  const read = vi.spyOn(octopThreadsApi, "history");
  const socket = vi.spyOn(chatStore, "hasLiveSocket").mockReturnValue(true);
  await advance(20000);
  expect(read).not.toHaveBeenCalled();
  socket.mockReturnValue(false);
  fireEvent.click(screen.getByRole("button", { name: "结束对话" }));
  await advance(6000);
  expect(read).not.toHaveBeenCalled();
});
it("bounds a missing history response and ignores its completion after expiry", async () => {
  const messages = await beginDelegation();
  let deliver!: () => void;
  const read = vi.spyOn(octopThreadsApi, "history").mockImplementation(
    () =>
      new Promise((resolve) => {
        deliver = () =>
          resolve({
            thread_id: "personal",
            collaboration: finished,
            turn_active: false,
            messages,
          });
      }),
  );
  await advance(90001);
  await act(async () => deliver());
  expect(read).toHaveBeenCalledTimes(1);
  expect(speak).not.toHaveBeenCalled();
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("dialog")).not.toHaveAttribute(
    "data-phase",
    "thinking",
  );
});
it.each([
  { project_path: "private" },
  { thread_id: "wrong" },
  { hitl_pending: {} },
  { collaboration: { ...running, phase: "waiting_user" } },
])(
  "does not read a reply from an unsafe scope or an approval %j",
  async (override) => {
    const messages = await beginDelegation();
    const read = vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
      thread_id: "personal",
      messages,
      collaboration: finished,
      ...override,
    } as Awaited<ReturnType<typeof octopThreadsApi.history>>);
    await advance(10000);
    expect(read).toHaveBeenCalledTimes(1);
    expect(speak).not.toHaveBeenCalled();
    expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
  },
);

it("reattaches an unfocused dropped stream once without sending a duplicate question", async () => {
  const messages = await beginDelegation();
  const snapshot = chatStore.getSnapshot;
  const stuck = { ...snapshot("personal"), isStreaming: true };
  vi.spyOn(chatStore, "getSnapshot").mockImplementation((id) =>
    id === "personal" ? stuck : snapshot(id),
  );
  const subscribe = vi.spyOn(chatStore, "attachThread").mockResolvedValue();
  const read = vi
    .spyOn(octopThreadsApi, "history")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({
      thread_id: "personal",
      turn_active: true,
      collaboration: running,
      messages,
    })
    .mockResolvedValueOnce({
      thread_id: "personal",
      turn_active: false,
      collaboration: finished,
      messages,
    });
  await advance(350);
  expect(subscribe).not.toHaveBeenCalled();
  await advance(4500);
  expect(subscribe).toHaveBeenCalledExactlyOnceWith(
    "personal",
    "xiaotong",
    "personal",
  );
  expect(speak).not.toHaveBeenCalled();
  await advance(4500);
  expect(subscribe).toHaveBeenCalledTimes(1);
  expect(read).toHaveBeenCalledTimes(3);
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
  expect(chatStore.getFocusedChatSession()).toBe("other-thread");
  expect(speak).toHaveBeenCalledExactlyOnceWith("result", "昨日完成三单");
});
it("ignores a response arriving after hangup", async () => {
  const messages = await beginDelegation();
  let deliver!: () => void;
  const read = vi.spyOn(octopThreadsApi, "history").mockImplementation(
    () =>
      new Promise((resolve) => {
        deliver = () =>
          resolve({
            thread_id: "personal",
            collaboration: finished,
            turn_active: false,
            messages,
          });
      }),
  );
  await advance(350);
  fireEvent.click(screen.getByRole("button", { name: "结束对话" }));
  await act(async () => deliver());
  await advance(4500);
  expect(read).toHaveBeenCalledTimes(1);
  expect(speak).not.toHaveBeenCalled();
  expect(chatStore.getSnapshot("personal").collaboration?.active).toBe(true);
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});

it.each([54000, 207000])(
  "waits for a confirmed %ims delegation and only reads the final answer",
  async (duration) => {
    const messages = await beginDelegation();
    const started = Date.now();
    vi.spyOn(octopThreadsApi, "history").mockImplementation(async () => {
      const active = Date.now() - started < duration;
      return {
        thread_id: "personal",
        collaboration: active ? running : finished,
        turn_active: false,
        messages,
      };
    });
    await advance(duration - 1);
    expect(speak).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toHaveAttribute(
      "data-phase",
      "thinking",
    );
    await advance(5000);
    expect(speak).toHaveBeenCalledExactlyOnceWith("result", "昨日完成三单");
    expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
    expect(chatStore.getFocusedChatSession()).toBe("other-thread");
  },
);
it("keeps a healthy long-running voice turn through a later socket loss", async () => {
  const messages = await beginDelegation();
  const socket = vi.spyOn(chatStore, "hasLiveSocket").mockReturnValue(true);
  const history = vi
    .spyOn(octopThreadsApi, "history")
    .mockResolvedValue({ thread_id: "personal", turn_active: true, messages });
  await advance(201000);
  expect(history.mock.calls.length).toBeLessThan(8);
  expect(speak).not.toHaveBeenCalled();
  socket.mockReturnValue(false);
  history.mockResolvedValue({
    thread_id: "personal",
    turn_active: false,
    collaboration: finished,
    messages,
  });
  await advance(5000);
  expect(speak).toHaveBeenCalledExactlyOnceWith("result", "昨日完成三单");
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});
it("announces a rejected pinned follow-up once per attempt and never changes topic", async () => {
  const messages = await beginDelegation();
  vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
    thread_id: "personal",
    turn_active: false,
    collaboration: finished,
    messages,
  });
  await advance(400);
  expect(speak).toHaveBeenCalledTimes(1);
  viewer.id = 17;
  speak.mockClear();
  vi.mocked(octopThreadsApi.list).mockResolvedValue([
    {
      thread_id: "personal",
      channel_type: "dashboard",
      turn_active: true,
    } as OctopThread,
  ]);
  await act(async () => events.text("查今天", true));
  await act(async () => events.text("那今天呢", true));
  expect(speak).toHaveBeenCalledTimes(2);
  expect(speak.mock.calls[0][1]).toContain("未提交");
  expect(speak.mock.calls[0][0]).not.toEqual(speak.mock.calls[1][0]);
  expect(octopThreadsApi.create).toHaveBeenCalledTimes(1);
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});
it("reconciles an old busy flag only after the pinned private thread is confirmed idle", async () => {
  await beginDelegation();
  const history = vi
    .spyOn(octopThreadsApi, "history")
    .mockImplementation(() => new Promise(() => {}));
  await advance(90001);
  expect(history).toHaveBeenCalledTimes(1);
  expect(chatStore.getSnapshot("personal").collaboration?.active).toBe(true);
  vi.mocked(octopThreadsApi.list).mockResolvedValue([
    {
      thread_id: "personal",
      channel_type: "dashboard",
      turn_active: false,
      collaboration: finished,
    } as OctopThread,
  ]);
  await act(async () => events.text("你好小通查今天", true));
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(2);
  expect(vi.mocked(chatStore.sendTurn).mock.calls[1][0]).toEqual("personal");
  expect(octopThreadsApi.create).toHaveBeenCalledTimes(1);
});

it("keeps waiting when live progress arrives during a stalled history read", async () => {
  const messages = await beginDelegation();
  let deliver!: () => void;
  vi.spyOn(octopThreadsApi, "history").mockImplementation(
    () =>
      new Promise((resolve) => {
        deliver = () =>
          resolve({
            thread_id: "personal",
            collaboration: { ...finished, updated_at: 3 },
            turn_active: false,
            messages,
          });
      }),
  );
  await advance(70000);
  act(() =>
    chatStore.setCollaboration("personal", {
      ...running,
      phase: "summarizing",
      updated_at: 2,
    }),
  );
  await advance(30000);
  await act(async () => deliver());
  expect(speak).toHaveBeenCalledExactlyOnceWith("result", "昨日完成三单");
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});
it("stops delegated work observation when visibility is lost", async () => {
  await beginDelegation();
  const read = vi.spyOn(octopThreadsApi, "history");
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  await advance(240000);
  expect(read).not.toHaveBeenCalled();
  expect(speak).not.toHaveBeenCalled();
});
it("discards a pending result when the account changes", async () => {
  const view = render(<ChatWake />);
  fireEvent.click(screen.getByRole("button", { name: "语音对话" }));
  await waitFor(() =>
    expect(screen.getByRole("dialog")).toHaveAttribute(
      "data-phase",
      "listening",
    ),
  );
  vi.useFakeTimers();
  await act(async () => events.text("查昨天", true));
  const user = chatStore.getSnapshot("personal").messages[0];
  act(() => chatStore.setCollaboration("personal", running));
  let deliver!: () => void;
  const read = vi.spyOn(octopThreadsApi, "history").mockImplementation(
    () =>
      new Promise((resolve) => {
        deliver = () =>
          resolve({
            thread_id: "personal",
            turn_active: false,
            collaboration: finished,
            messages: [
              { id: user.id, role: "user", content: user.content },
              { role: "assistant", id: "old-answer", content: "不能播放" },
            ],
          });
      }),
  );
  await advance(350);
  viewer.id = 18;
  view.rerender(<ChatWake />);
  await act(async () => deliver());
  await advance(90000);
  expect(read).toHaveBeenCalledTimes(1);
  expect(speak).not.toHaveBeenCalled();
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("waits past a direct expert tool acknowledgement until delegation_pending clears", async () => {
  await open({ ...composer, agentId: "other" });
  vi.useFakeTimers();
  await act(async () => events.text("杭州的。", true));
  const user = chatStore.getSnapshot("personal").messages[0];
  const ack = {
    id: "ack-1",
    role: "assistant" as const,
    content: "好，我请售后质量专家单独查一下杭州的。",
    timestamp: Date.now(),
  };
  const tool = {
    id: "tool-1",
    role: "assistant" as const,
    content: "",
    timestamp: Date.now(),
    toolData: { callId: "c1", name: "task_create", status: "done" as const },
  };
  const read = vi
    .spyOn(octopThreadsApi, "history")
    .mockResolvedValueOnce({
      thread_id: "personal",
      turn_active: false,
      collaboration: finished,
      delegation_pending: true,
      messages: [
        { id: user.id, role: "user", content: user.content },
        {
          id: "ack-1",
          role: "assistant",
          content: ack.content,
          agent_id: "xiaotong",
        },
      ],
    })
    .mockResolvedValueOnce({
      thread_id: "personal",
      turn_active: false,
      collaboration: finished,
      delegation_pending: false,
      messages: [
        { id: user.id, role: "user", content: user.content },
        {
          id: "ack-1",
          role: "assistant",
          content: ack.content,
          agent_id: "xiaotong",
        },
        {
          id: "final-1",
          role: "assistant",
          content: "杭州 B 端净质退率 1.9%。",
          agent_id: "xiaotong",
        },
      ],
    });
  act(() => chatStore.setMessages("personal", [user, tool, ack]));
  await advance(10);
  expect(speak).not.toHaveBeenCalled();
  await advance(4500);
  expect(read).toHaveBeenCalledTimes(2);
  expect(speak).toHaveBeenCalledExactlyOnceWith(
    "final-1",
    "杭州 B 端净质退率 1.9%。",
  );
  expect(chatStore.sendTurn).toHaveBeenCalledTimes(1);
});
