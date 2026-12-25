import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type OctopThread,
  octopThreadsApi,
} from "../../api/modules/octopThreads";
import type { OctopAgent } from "../../context/AgentContext";
import { primaryExpert, voiceThread, voiceReply } from "./primaryThread";
import type { VoiceComposer } from "./voiceComposer";

const state = vi.hoisted(() => ({ busy: false, draft: "" }));
vi.mock("../../pages/Chat/hooks/chatStore", () => ({
  getSnapshot: () => ({ messages: [], isStreaming: state.busy }),
  readInputDraft: () => state.draft,
  emitSessionEvent: vi.fn(),
}));
vi.mock("../../api/modules/octopThreads", () => ({
  octopThreadsApi: {
    list: vi.fn(),
    create: vi.fn(),
  },
}));
const agent = (id: string, opts: Partial<OctopAgent> = {}) =>
  ({
    agent_id: id,
    name: "小通",
    user_id: 1,
    is_owner: true,
    ...opts,
  }) as OctopAgent;
const row = (id: string, opts: Partial<OctopThread> = {}) =>
  ({ thread_id: id, channel_type: "dashboard", ...opts }) as OctopThread;
const active: VoiceComposer = {
  owner: 1,
  agentId: "primary",
  threadId: "current",
  occupied: false,
  recording: false,
};
const choose = (
  composer: VoiceComposer | null = active,
  pinned: string | null = null,
  owner = 1,
) =>
  voiceThread(
    owner,
    "primary",
    pinned,
    () => composer,
    () => true,
  );
beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  state.busy = false;
  state.draft = "";
  vi.mocked(octopThreadsApi.list).mockResolvedValue([row("current")]);
  vi.mocked(octopThreadsApi.create).mockResolvedValue({
    thread_id: "personal",
    session_key: "private",
  });
});
describe("primary voice scope", () => {
  it("uses the user's local primary, excluding renamed peers, teams and shared agents", () => {
    const owner = agent("primary", {
      name: "小通 · 助手",
      is_team_primary: true,
    });
    const others = [
      agent("team", { kind: "team", is_team_primary: true }),
      agent("peer", { bridge: true }),
      agent("shared", { is_owner: false }),
      agent("foreign", { user_id: 2 }),
    ];
    const named = agent("named");
    expect(primaryExpert([...others, named, owner], 1)).toBe(named);
    expect(primaryExpert([...others, owner], 1)).toBe(owner);
    expect(
      primaryExpert([named, agent("main", { is_team_primary: true })], 1)
        ?.agent_id,
    ).toBe("main");
    expect(primaryExpert(others, 1)).toBeUndefined();
    expect(primaryExpert([agent("1"), agent("2")], 1)).toBeUndefined();
  });
  it("continues the active Xiaotong private chat with no changes to the visible composer", async () => {
    expect(await choose()).toEqual({ id: "current", existing: true });
    expect(octopThreadsApi.create).not.toHaveBeenCalled();
  });
  it.each([
    { channel_type: "feishu" },
    { project_path: "private" },
    { turn_active: true },
    { awaiting_user: true },
    { pending_plan_path: "pending" },
  ])("isolates an unsafe context %j", async (opts) => {
    vi.mocked(octopThreadsApi.list).mockResolvedValue([row("current", opts)]);
    expect((await choose())?.id).toBe("personal");
  });
  it("resumes only a validated voice conversation for the same user and expert", async () => {
    await choose({ ...active, agentId: "other" });
    vi.mocked(octopThreadsApi.list).mockResolvedValue([
      row("unrelated"),
      row("personal"),
    ]);
    expect(await choose(null)).toEqual({ id: "personal", existing: true });
    expect((await choose(null, null, 2))?.existing).toBe(false);
    vi.mocked(octopThreadsApi.list).mockResolvedValue([
      row("personal", { project_path: "moved" }),
    ]);
    expect((await choose(null))?.existing).toBe(false);
  });
  it("keeps drafts, approvals and concurrent turns out of voice", async () => {
    expect((await choose({ ...active, occupied: true }))?.id).toBe("personal");
    state.draft = "未完成";
    expect((await choose())?.id).toBe("personal");
    state.draft = "";
    state.busy = true;
    expect(await choose(active, "current")).toBeUndefined();
    expect(await choose({ ...active, recording: true })).toBeUndefined();
  });
  it("drops a late resolution when the voice stage has already closed", async () => {
    let live = true;
    const result = voiceThread(
      1,
      "primary",
      null,
      () => null,
      () => live,
    );
    live = false;
    expect(await result).toBeUndefined();
    expect(octopThreadsApi.create).not.toHaveBeenCalled();
  });
});

it("returns only the assistant reply after the submitted voice message", () => {
  const old = {
    id: "old",
    role: "assistant" as const,
    timestamp: 1,
    content: "旧结果",
  };
  const question = {
    id: "spoken",
    role: "user" as const,
    timestamp: 2,
    content: "查询",
  };
  const latest = { ...old, id: "new", timestamp: 3, content: "已完成" };
  const transcript = [old, question];
  expect(voiceReply(transcript, "spoken", "primary")).toBeUndefined();
  expect(
    voiceReply(
      [...transcript, { ...latest, speakerAgentId: "other" }],
      "spoken",
      "primary",
    ),
  ).toBeUndefined();
  expect(
    voiceReply(
      [...transcript, { ...latest, status: "error" }],
      "spoken",
      "primary",
    ),
  ).toBeUndefined();
  expect(
    voiceReply([...transcript, latest], "elsewhere", "primary"),
  ).toBeUndefined();
  expect(voiceReply([...transcript, latest], "spoken", "primary")).toBe(latest);
});

it("ignores empty trailing placeholders and reads only outward text blocks", () => {
  const question = {
    id: "q",
    role: "user" as const,
    timestamp: 1,
    content: "问题",
  };
  const answer = {
    id: "a",
    role: "assistant" as const,
    timestamp: 2,
    content: "",
    contentBlocks: [
      { type: "thinking" as const, content: "私有推理" },
      { type: "text" as const, content: "业务结论" },
    ],
  };
  const tail = {
    id: "last",
    role: "assistant" as const,
    timestamp: 3,
    content: "  ",
  };
  expect(voiceReply([question, answer, tail], "q", "xiaotong")?.content).toBe(
    "业务结论",
  );
});
