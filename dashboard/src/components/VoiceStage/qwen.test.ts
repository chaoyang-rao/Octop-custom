import { afterEach, expect, it, vi } from "vitest";
import { QwenCall, cloudSettings } from "./qwen";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
function fixture(primary = false, sample = false) {
  const packets: {
    type: string;
    item?: { output: string; call_id: string };
    response?: { instructions: string };
    audio?: string;
  }[] = [];
  const close = vi.fn();
  let receive: (e: unknown) => void;
  const postMessage = vi.fn(async (p: { op: string; packet?: string }) => {
    if (p.op === "read")
      return new Promise((resolve) => {
        receive = resolve;
      });
    if (p.op === "send") packets.push(JSON.parse(p.packet!));
    if (p.op === "close") close();
    if (p.op === "status") return { configured: true, voice: "Maia", spent: 0 };
    return true;
  });
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  const stop = vi.fn(),
    start = vi.fn();
  const hooks = {
    state: vi.fn(),
    ask: vi.fn(() => true),
    exit: vi.fn(),
    idle: vi.fn(),
    error: vi.fn(),
    caption: vi.fn(),
    primary,
    ...(sample && { sampleDone: vi.fn() }),
  };
  const nodes: { onended?: () => void }[] = [];
  const audio = {
    currentTime: 0,
    createBuffer: () => ({
      duration: 0.1,
      getChannelData: () => new Float32Array(1),
    }),
    createBufferSource: () => {
      const node = {
        start,
        stop,
        connect: vi.fn(),
        disconnect: vi.fn(),
        onended: undefined,
      };
      nodes.push(node);
      return node;
    },
  } as unknown as AudioContext;
  const call = new QwenCall(1, audio, hooks);
  const tick = async () => {
    for (let i = 0; i < 6; i++) await Promise.resolve();
  };
  const emit = async (type: string, fields: object = {}) => {
    receive({ type, ...fields });
    await tick();
  };
  const open = async () => {
    void call.start("Maia", "负利润");
    await tick();
    await emit("session.created");
    await emit("session.updated");
  };
  return {
    call,
    emit,
    packets,
    hooks,
    close,
    start,
    stop,
    open,
    postMessage,
    nodes,
  };
}
it("waits for session.updated before sending 16 kHz PCM and drops all frames after standby", async () => {
  vi.useFakeTimers();
  const { call, packets, open, hooks, close } = fixture();
  call.feed(new Float32Array(4800), 48000);
  expect(packets).toHaveLength(0);
  await open();
  expect(packets[0]).toMatchObject({
    type: "session.update",
    session: {
      turn_detection: { type: "semantic_vad_ec" },
      audio: { output: { voice: "Maia", format: { sample_rate: 24000 } } },
      tools: [{ type: "function", function: { name: "ask_octop" } }],
    },
  });
  expect(atob(packets[1].audio!)).toHaveLength(3200);
  vi.advanceTimersByTime(119999);
  expect(hooks.idle).not.toHaveBeenCalled();
  vi.advanceTimersByTime(1);
  expect(hooks.idle).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalledOnce();
  call.feed(new Float32Array(1600), 16000);
  expect(packets).toHaveLength(2);
});
it("barge-in flushes playback and rejects stale audio and tool calls", async () => {
  const { call, open, emit, packets, stop, start, hooks } = fixture();
  await open();
  await emit("response.created", { response: { id: "old" } });
  await emit("response.audio.delta", { response_id: "old", delta: "AAA=" });
  await emit("input_audio_buffer.speech_started", { item_id: "new" });
  expect(stop).toHaveBeenCalledOnce();
  expect(packets.at(-1)?.type).toBe("response.cancel");
  await emit("response.audio.delta", { response_id: "old", delta: "AAA=" });
  await emit("response.done", {
    response: {
      id: "old",
      status: "completed",
      output: [{ type: "function_call", call_id: "old", name: "ask_octop" }],
    },
  });
  expect(start).toHaveBeenCalledOnce();
  expect(hooks.ask).not.toHaveBeenCalled();
  call.close();
});
it("forwards only the matching final transcript once and returns a short tool result", async () => {
  const { call, open, emit, packets, hooks } = fixture();
  await open();
  await emit("input_audio_buffer.committed", { item_id: "current" });
  const response = {
    id: "r1",
    status: "completed",
    output: [
      {
        type: "function_call",
        call_id: "unique",
        name: "ask_octop",
        arguments: '{"text":"send a message"}',
      },
    ],
  };
  await emit("response.done", { response });
  await emit("conversation.item.input_audio_transcription.completed", {
    item_id: "old",
    transcript: "取消",
  });
  expect(hooks.ask).not.toHaveBeenCalled();
  await emit("conversation.item.input_audio_transcription.completed", {
    item_id: "current",
    transcript: "查询负利润",
  });
  await emit("response.done", { response });
  expect(hooks.ask).toHaveBeenCalledExactlyOnceWith("查询负利润");
  call.result("共三单。\n|明细|\nhttps://example.com");
  expect(packets.at(-2)?.item).toEqual({
    type: "function_call_output",
    output: "共三单。",
    call_id: "unique",
  });
  expect(packets.at(-1)?.type).toBe("response.create");
  call.close();
});
it("never submits a busy turn or forwards a muted reply to the speaker", async () => {
  const { call, open, emit, hooks, start, packets } = fixture();
  await open();
  hooks.ask.mockReturnValue(false);
  call.mute(true);
  await emit("response.created", { response: { id: "r1" } });
  await emit("response.audio.delta", { response_id: "r1", delta: "AAA=" });
  expect(start).not.toHaveBeenCalled();
  await emit("conversation.item.input_audio_transcription.completed", {
    transcript: "查询",
  });
  await emit("response.done", {
    response: {
      id: "r1",
      status: "completed",
      output: [{ type: "function_call", call_id: "a", name: "ask_octop" }],
    },
  });
  expect(packets.at(-2)?.item?.output).toContain("未提交");
  call.close();
});
it("uses host-only credentials, closes on errors and ignores late replies", async () => {
  const { open, emit, close, postMessage, hooks } = fixture();
  expect(await cloudSettings(1)).toEqual({
    configured: true,
    voice: "Maia",
    spent: 0,
  });
  await open();
  await emit("error", { error: { code: "quota" } });
  expect(close).toHaveBeenCalledOnce();
  expect(hooks.error).toHaveBeenCalledOnce();
  expect(JSON.stringify(postMessage.mock.calls)).not.toContain("Bearer");
});

it("includes an explicit spoken sample for an empty Qwen session, without a microphone or a tool", async () => {
  const { open, packets, call, hooks, emit } = fixture(false, true);
  await open();
  expect(packets.map((p) => p.type)).toEqual([
    "session.update",
    "response.create",
  ]);
  expect(packets[0]).toMatchObject({ session: { turn_detection: null } });
  expect(packets[1].response?.instructions).toContain("你好，我是小通");
  await emit("response.done", {
    response: { id: "silent", status: "completed" },
  });
  expect(hooks.error).toHaveBeenCalledWith(false, "no_audio");
  call.close();
});
const memoryTool = {
  id: "response-memory",
  status: "completed",
  output: [
    {
      type: "function_call",
      call_id: "memory1",
      name: "ask_octop",
      arguments: "{}",
    },
  ],
};
it.each([true, false])(
  "streams native chat without ASR completion or expert work (primary=%s)",
  async (primary) => {
    const { call, open, emit, packets, hooks, start } = fixture(primary);
    await open();
    expect(packets[0]).toMatchObject({
      session: {
        turn_detection: { type: "semantic_vad_ec" },
        tools: [{ function: { name: "ask_octop" } }],
      },
    });
    expect(packets[0]).not.toHaveProperty(
      "session.turn_detection.create_response",
      false,
    );
    await emit("input_audio_buffer.speech_started", { item_id: "t1" });
    await emit("input_audio_buffer.speech_stopped", { item_id: "t1" });
    await emit("response.created", { response: { id: "r" } });
    await emit("response.audio.delta", { response_id: "r", delta: "AAA=" });
    await emit("response.audio_transcript.delta", {
      response_id: "r",
      delta: "你好呀",
    });
    expect(start).toHaveBeenCalledOnce();
    await emit("conversation.item.input_audio_transcription.completed", {
      item_id: "t1",
      transcript: "你好",
    });
    await emit("response.done", {
      response: { id: "r", status: "completed", output: [] },
    });
    expect(hooks.caption).toHaveBeenLastCalledWith("assistant", "你好呀");
    expect(hooks.ask).not.toHaveBeenCalled();
    expect(packets).toHaveLength(1);
    call.close();
  },
);
it("hands off a memory request once and only after a tool call plus final transcript", async () => {
  const { open, packets, call, emit, hooks } = fixture(true);
  await open();
  const item_id = "input1";
  await emit("input_audio_buffer.speech_started", { item_id });
  await emit("conversation.item.input_audio_transcription.delta", {
    item_id,
    text: "记住",
    stash: "我的偏",
  });
  expect(hooks.caption).toHaveBeenLastCalledWith("user", "记住我的偏");
  await emit("conversation.item.input_audio_transcription.delta", {
    item_id,
    text: "记住我",
    stash: "的偏好",
  });
  expect(hooks.caption).toHaveBeenLastCalledWith("user", "记住我的偏好");
  expect(hooks.ask).not.toHaveBeenCalled();
  await emit("input_audio_buffer.speech_stopped", { item_id });
  await emit("input_audio_buffer.committed", { item_id });
  for (let i = 0; i < 2; i++)
    await emit("conversation.item.input_audio_transcription.completed", {
      item_id,
      transcript: "记住我的偏好。",
    });
  expect(hooks.ask).not.toHaveBeenCalled();
  await emit("response.done", { response: memoryTool });
  await emit("response.done", { response: memoryTool });
  expect(hooks.ask).toHaveBeenCalledExactlyOnceWith("记住我的偏好。");
  call.result("小通已收到。");
  expect(packets.at(-2)?.item?.output).toBe("小通已收到。");
  expect(packets.at(-1)?.type).toBe("response.create");
  call.close();
});
it("settles an empty tool result without creating a spoken placeholder", async () => {
  const { open, packets, call, emit, hooks } = fixture(true);
  await open();
  await emit("conversation.item.input_audio_transcription.completed", {
    transcript: "上次我们说了什么？",
  });
  await emit("response.done", { response: memoryTool });
  call.result("  ");
  expect(hooks.ask).toHaveBeenCalledOnce();
  expect(packets.at(-1)?.item?.output).toContain("no_text");
  expect(packets.some((p) => p.type === "response.create")).toBe(false);
  expect(hooks.state).toHaveBeenLastCalledWith("listening");
  call.close();
});
it("does not interrupt a new question with late tool readback", async () => {
  const { open, packets, call, emit } = fixture(true);
  await open();
  await emit("input_audio_buffer.committed", { item_id: "one" });
  await emit("conversation.item.input_audio_transcription.completed", {
    item_id: "one",
    transcript: "查昨天的数据",
  });
  await emit("response.done", { response: memoryTool });
  await emit("input_audio_buffer.speech_started", { item_id: "two" });
  call.result("昨天有三单");
  expect(packets.some((p) => p.item?.call_id === "memory1")).toBe(false);
  expect(packets.some((p) => p.type === "response.create")).toBe(false);
  call.close();
});
it("abandons a tool call without a matching transcript without disconnecting", async () => {
  vi.useFakeTimers();
  const { open, packets, call, emit, hooks } = fixture();
  await open();
  await emit("response.done", { response: memoryTool });
  vi.advanceTimersByTime(6050);
  expect(hooks.error).not.toHaveBeenCalled();
  expect(hooks.ask).not.toHaveBeenCalled();
  expect(packets.at(-1)?.item?.output).toContain("not_submitted");
  expect(hooks.state).toHaveBeenLastCalledWith("listening");
  call.close();
});
it("clears interrupted captions and discards late and stale items", async () => {
  const { open, call, emit, hooks } = fixture();
  await open();
  await emit("response.created", { response: { id: "r" } });
  await emit("response.audio_transcript.delta", {
    response_id: "r",
    delta: "这次",
  });
  await emit("response.audio_transcript.delta", {
    response_id: "r",
    delta: "一共",
  });
  expect(hooks.caption).toHaveBeenLastCalledWith("assistant", "这次一共");
  await emit("input_audio_buffer.speech_started", { item_id: "second" });
  await emit("response.audio_transcript.done", {
    response_id: "r",
    transcript: "旧回答",
  });
  await emit("conversation.item.input_audio_transcription.delta", {
    item_id: "first",
    text: "旧问题",
  });
  expect(hooks.caption).toHaveBeenLastCalledWith("user", "");
  call.close();
});

it("starts the two-minute window at playback drain, and renews it for the next turn", async () => {
  vi.useFakeTimers();
  const { open, emit, nodes, hooks, call } = fixture(true);
  await open();
  for (const n of [1, 2]) {
    const item_id = "turn" + n,
      response_id = "reply" + n;
    await emit("input_audio_buffer.speech_started", { item_id });
    // The server may commit without emitting a separate speech_stopped.
    await emit("input_audio_buffer.committed", { item_id });
    await emit("conversation.item.input_audio_transcription.delta", {
      item_id,
      stash: "第" + n + "句",
    });
    expect(hooks.caption).toHaveBeenLastCalledWith("user", "第" + n + "句");
    await emit("response.created", { response: { id: response_id } });
    await emit("response.audio_transcript.delta", {
      response_id,
      delta: "第" + n + "个回答",
    });
    await emit("response.audio.delta", { response_id, delta: "AAA=" });
    await emit("response.done", {
      response: { id: response_id, status: "completed", output: [] },
    });
    vi.advanceTimersByTime(9000);
    nodes.at(-1)!.onended?.();
    expect(hooks.state).toHaveBeenLastCalledWith("listening");
    vi.advanceTimersByTime(119999);
    expect(hooks.idle).not.toHaveBeenCalled();
  }
  vi.advanceTimersByTime(1);
  expect(hooks.idle).toHaveBeenCalledOnce();
  expect(hooks.error).not.toHaveBeenCalled();
  call.close();
});
