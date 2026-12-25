import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QwenCall } from "./qwen";
import { VoiceContext } from "./voiceContext";

type Posted = {
  session: string;
  op: string;
  packet?: string;
  phase?: string;
  reason?: string;
};
type Read = {
  resolve: (value: unknown) => void;
  reject: (error: Error) => void;
};

function fixture(preview = false, context?: VoiceContext) {
  const opens: string[] = [];
  const reads = new Map<string, Read>();
  const posts: Posted[] = [];
  let hold = false;
  let rejectSend: ((e: Error) => void) | undefined;
  const postMessage = vi.fn(async (body: Posted) => {
    posts.push(body);
    if (body.op === "open") opens.push(body.session);
    if (body.op === "read")
      return new Promise((resolve, reject) =>
        reads.set(body.session, { resolve, reject }),
      );
    if (hold && body.op === "send")
      return new Promise((_resolve, reject) => {
        hold = false;
        rejectSend = reject;
      });
    return true;
  });
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  const hooks = {
    context,
    state: vi.fn(),
    retry: vi.fn(),
    error: vi.fn(),
    ask: vi.fn(() => true),
    idle: vi.fn(),
    exit: vi.fn(),
    caption: vi.fn(),
    ...(preview && { sampleDone: vi.fn() }),
  };
  const call = new QwenCall(1, {} as AudioContext, hooks);
  const tick = async (ms = 0) => {
    await vi.advanceTimersByTimeAsync(ms);
  };
  const emit = async (
    type: string,
    fields: object = {},
    session = opens.at(-1)!,
  ) => {
    reads.get(session)!.resolve({ type, ...fields });
    await tick();
  };
  const handshake = async () => {
    await emit("session.created");
    await emit("session.updated");
  };
  async function start(first = "") {
    void call.start("Cindy", "词库", first);
    await tick();
  }
  const drop = async (reason = "network") => {
    reads.get(opens.at(-1)!)!.reject(new Error(reason));
    await tick();
  };
  const ask = async () => {
    await emit("input_audio_buffer.committed", { item_id: "old" });
    await emit("conversation.item.input_audio_transcription.completed", {
      transcript: "查测试数据",
      item_id: "old",
    });
    await emit("response.done", {
      response: {
        status: "completed",
        output: [
          { type: "function_call", name: "ask_octop", call_id: "first-tool" },
        ],
      },
    });
  };
  const packets = (session = opens.at(-1)) =>
    posts
      .filter((p) => p.session === session && p.op === "send")
      .map((p) => JSON.parse(p.packet!));
  return {
    opens,
    posts,
    hooks,
    call,
    emit,
    start,
    tick,
    handshake,
    drop,
    ask,
    packets,
    hold: () => {
      hold = true;
    },
    lateSend: () => {
      hold = false;
      rejectSend?.(new Error("closed"));
    },
  };
}
beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
it("reconnects with a new id and the selected voice, fencing late errors and not replaying audio or the wake question", async () => {
  const x = fixture();
  await x.start("测试问题");
  await x.handshake();
  x.hold();
  x.call.feed(new Float32Array(640), 16000);
  await x.drop();
  expect(x.hooks.retry).toHaveBeenCalledWith(1, "network");
  x.call.feed(new Float32Array(640), 16000);
  await x.tick(999);
  expect(x.opens).toHaveLength(1);
  await x.tick(1);
  expect(new Set(x.opens).size).toBe(2);
  x.call.feed(new Float32Array(640), 16000);
  await x.handshake();
  x.lateSend();
  await x.tick();
  expect(x.packets()).toHaveLength(1);
  expect(x.packets()[0]).toMatchObject({
    type: "session.update",
    session: { audio: { output: { voice: "Cindy" } } },
  });
  expect(x.hooks.retry).toHaveBeenLastCalledWith(0, "ok");
  expect(x.hooks.error).not.toHaveBeenCalled();
  x.call.feed(new Float32Array(640), 16000);
  expect(x.packets()[1].type).toBe("input_audio_buffer.append");
  x.call.close();
});
it("limits a flapping connection to three retries after 1/2/4 seconds", async () => {
  const x = fixture();
  await x.start();
  for (const delay of [1000, 2000, 4000]) {
    await x.handshake();
    await x.drop("timeout");
    const count = x.opens.length;
    await x.tick(delay - 1);
    expect(x.opens).toHaveLength(count);
    await x.tick(1);
    expect(x.opens).toHaveLength(count + 1);
  }
  await x.handshake();
  await x.drop();
  await x.tick(60000);
  expect(x.opens).toHaveLength(4);
  expect(x.hooks.error).toHaveBeenCalledExactlyOnceWith(false, "network");
  expect(x.posts.some((p) => p.phase === "exhausted")).toBe(true);
});
it.each([
  "auth",
  "keychain",
  "missing",
  "budget",
  "quota",
  "rate_limit",
  "protocol",
])("does not retry a persistent %s error", async (reason) => {
  const x = fixture();
  await x.start();
  await x.drop(reason);
  await x.tick(18000);
  expect(x.hooks.error).toHaveBeenCalledExactlyOnceWith(
    reason === "budget",
    reason,
  );
  expect(x.opens).toHaveLength(1);
});
it("does not retry previews or reopen after the caller hangs up during backoff", async () => {
  for (const preview of [true, false]) {
    const x = fixture(preview);
    await x.start();
    await x.drop();
    x.call.close();
    await x.tick(30000);
    expect(x.opens).toHaveLength(1);
    expect(x.hooks.retry).toHaveBeenCalledTimes(preview ? 0 : 1);
  }
});
it("keeps standby idle and user cancellation separate from transient failures", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await x.tick(120001);
  expect(x.hooks.idle).toHaveBeenCalledOnce();
  expect(x.hooks.retry).not.toHaveBeenCalled();
  const y = fixture();
  await y.start();
  await y.drop();
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  await y.tick(2000);
  expect(y.hooks.exit).toHaveBeenCalledOnce();
  expect(y.opens).toHaveLength(1);
});
it("recovers a timed out handshake and ignores its late session.created", async () => {
  const x = fixture();
  await x.start();
  for (let i = 0; i < 100; i++) x.call.feed(new Float32Array(2048), 48000);
  expect(x.hooks.retry).not.toHaveBeenCalled();
  await x.tick(13000);
  await x.handshake();
  await x.emit("session.created", {}, x.opens[0]);
  expect(x.packets(x.opens[0])).toHaveLength(0);
  expect(x.packets()).toHaveLength(1);
  x.call.close();
});
it.each(["backoff", "after"])(
  "relays one pending result during %s without reissuing the original task or using a stale tool id",
  async (when) => {
    const x = fixture();
    await x.start();
    await x.handshake();
    await x.ask();
    await x.drop();
    if (when === "backoff") x.call.result("共三条记录。");
    await x.tick(1000);
    await x.handshake();
    if (when === "after") x.call.result("共三条记录。");
    x.call.result("重复答复");
    expect(x.hooks.ask).toHaveBeenCalledOnce();
    expect(x.packets().map((p) => p.type)).toEqual([
      "session.update",
      "response.create",
    ]);
    expect(x.packets()[1].response.instructions).toContain("共三条记录。");
    expect(JSON.stringify(x.packets())).not.toMatch(
      /first-tool|查测试数据|重复答复/,
    );
    x.call.close();
  },
);
it("keeps a new turn alive when an old tool expires; diagnostics omit all user text", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await x.ask();
  await x.emit("input_audio_buffer.speech_started", { item_id: "new" });
  await x.emit("input_audio_buffer.speech_stopped", { item_id: "new" });
  await x.emit("response.done", {
    response: { status: "completed", output: [] },
  });
  x.call.result("旧资料");
  expect(x.packets()).toHaveLength(1);
  await x.emit("error", {
    error: {
      type: "invalid_request_error",
      message: "Unknown function call id: first-tool 私有信息",
    },
  });
  const events = x.posts.filter((p) => p.op === "diagnostic");
  expect(events).toContainEqual(
    expect.objectContaining({ phase: "interrupt", reason: "conflict" }),
  );
  expect(JSON.stringify(events)).not.toMatch(
    /first-tool|私有信息|旧资料|查测试数据/,
  );
  expect(x.hooks.error).not.toHaveBeenCalled();
  expect(x.hooks.retry).not.toHaveBeenCalled();
  x.call.close();
});

it("does not retry a second failure while the old channel is closing", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  x.hold();
  x.call.feed(new Float32Array(640), 16000);
  await x.drop();
  x.lateSend();
  await x.tick(1200);
  await x.handshake();
  expect(x.opens).toHaveLength(2);
  expect(x.hooks.retry.mock.calls).toEqual([
    [1, "network"],
    [0, "ok"],
  ]);
  x.call.close();
});

it("renews the retry allowance only after a stable connection", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await x.drop();
  await x.tick(1000);
  await x.handshake();
  await x.emit("input_audio_buffer.speech_started", { item_id: "next" });
  await x.tick(61000);
  await x.drop();
  expect(x.hooks.retry).toHaveBeenLastCalledWith(1, "network");
  x.call.close();
});

async function answered(
  x: ReturnType<typeof fixture>,
  item_id: string,
  late = false,
) {
  await x.emit("input_audio_buffer.speech_started", { item_id });
  await x.emit("input_audio_buffer.speech_stopped", { item_id });
  await x.emit("input_audio_buffer.committed", { item_id });
  const final = () =>
    x.emit("conversation.item.input_audio_transcription.completed", {
      item_id,
      transcript: "问题" + item_id,
    });
  if (!late) await final();
  await x.emit("response.created", { response: { id: "answer" + item_id } });
  await x.emit("response.audio_transcript.done", {
    response_id: "answer" + item_id,
    transcript: "答案" + item_id,
  });
  await x.emit("response.done", {
    response: { id: "answer" + item_id, status: "completed", output: [] },
  });
  if (late) await final();
}

it("retains final exchanges exactly once across repeated drops, including late ASR, without resubmitting input", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await answered(x, "甲");
  await x.drop();
  await x.tick(1000);
  await x.handshake();
  expect(x.packets().map((p) => p.type)).toEqual(["session.update"]);
  expect(x.packets()[0].session.instructions).toContain("答案甲");
  await answered(x, "乙", true);
  await x.drop();
  await x.tick(2000);
  await x.handshake();
  const text = x.packets()[0].session.instructions;
  for (const word of ["问题甲", "答案甲", "问题乙", "答案乙"])
    expect(text.split(word)).toHaveLength(2);
  expect(text.indexOf("答案甲")).toBeLessThan(text.indexOf("问题乙"));
  expect(x.hooks.ask).not.toHaveBeenCalled();
  expect(x.packets()).toHaveLength(1);
  expect(
    JSON.stringify(x.posts.filter((p) => p.op === "diagnostic")),
  ).not.toContain("问题甲");
  x.call.close();
});

it("carries context to a new call after standby, but never to voice previews or a new stage", async () => {
  const context = new VoiceContext();
  const x = fixture(false, context);
  await x.start();
  await x.handshake();
  await answered(x, "苹果");
  await x.tick(120001);
  expect(x.hooks.idle).toHaveBeenCalledOnce();
  const y = fixture(false, context);
  await y.start("继续");
  await y.handshake();
  expect(y.packets()[0].session.instructions).toContain("答案苹果");
  expect(
    y
      .packets()
      .filter((p) => p.type === "conversation.item.create")
      .map((p) => p.item.content[0].text),
  ).toEqual(["继续"]);
  y.call.close();
  const preview = fixture(true, context);
  await preview.start();
  await preview.handshake();
  expect(JSON.stringify(preview.packets())).not.toContain("答案苹果");
  preview.call.close();
  context.clear();
  const fresh = fixture(false, context);
  await fresh.start();
  await fresh.handshake();
  expect(JSON.stringify(fresh.packets())).not.toContain("答案苹果");
  fresh.call.close();
});

it("excludes partial, interrupted and pending tool speech, then remembers only the successful readback", async () => {
  const ctx = new VoiceContext(),
    x = fixture(false, ctx);
  await x.start();
  await x.handshake();
  await answered(x, "保留");
  await x.emit("input_audio_buffer.speech_started", { item_id: "partial" });
  await x.emit("conversation.item.input_audio_transcription.delta", {
    item_id: "partial",
    text: "临时字幕",
    stash: "未定",
  });
  await x.emit("input_audio_buffer.speech_stopped", { item_id: "partial" });
  await x.emit("response.created", { response: { id: "interrupted" } });
  await x.emit("response.audio_transcript.delta", {
    response_id: "interrupted",
    delta: "半句",
  });
  await x.emit("input_audio_buffer.speech_started", { item_id: "old" });
  await x.emit("input_audio_buffer.speech_stopped", { item_id: "old" });
  await x.emit("response.done", {
    response: { id: "interrupted", status: "completed" },
  });
  await x.emit("response.created", { response: { id: "before-tool" } });
  await x.emit("response.audio_transcript.done", {
    response_id: "before-tool",
    transcript: "我去查一下",
  });
  await x.ask();
  await x.drop();
  await x.tick(1000);
  await x.handshake();
  expect(x.packets()[0].session.instructions).toContain("答案保留");
  expect(JSON.stringify(x.packets())).not.toMatch(
    /临时字幕|未定|半句|我去查一下|查测试数据|first-tool/,
  );
  x.call.result("工具返回的明细");
  await x.emit("response.created", { response: { id: "readback" } });
  await x.emit("response.audio_transcript.done", {
    response_id: "readback",
    transcript: "总计三条",
  });
  await x.emit("response.done", {
    response: { id: "readback", status: "completed" },
  });
  expect(ctx.instructions()).toContain("总计三条");
  expect(ctx.instructions()).toContain("查测试数据");
  expect(ctx.instructions()).not.toMatch(
    /工具返回的明细|first-tool|我去查一下/,
  );
  expect(x.hooks.ask).toHaveBeenCalledOnce();
  x.call.close();
});

it("stops cloud audio while waiting for a long expert query and reads back the completed result only once", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await x.ask();
  await x.tick(119999);
  expect(x.call.localOnly).toBe(false);
  await x.tick(1);
  expect(x.call.localOnly).toBe(true);
  expect(x.hooks.idle).not.toHaveBeenCalled();
  const posted = x.posts.length;
  x.call.feed(new Float32Array(960), 48000);
  await x.tick(87000);
  expect(x.posts).toHaveLength(posted);
  x.call.result("最终有六条记录。");
  await x.tick();
  await x.handshake();
  expect(x.opens.length).toBe(2);
  expect(x.packets().map((p) => p.type)).toEqual([
    "session.update",
    "response.create",
  ]);
  expect(x.packets()[1].response.instructions).toContain("最终有六条记录");
  expect(JSON.stringify(x.packets())).not.toContain("first-tool");
  expect(x.hooks.ask).toHaveBeenCalledOnce();
  x.call.close();
});
it("lets a new spoken question supersede a parked result without an old call id", async () => {
  const x = fixture();
  await x.start();
  await x.handshake();
  await x.ask();
  await x.tick(120001);
  x.call.resumeWithSpeech("接着聊别的");
  await x.tick();
  await x.handshake();
  x.call.result("上题结果");
  expect(x.packets().map((p) => p.type)).toEqual([
    "session.update",
    "conversation.item.create",
    "response.create",
  ]);
  expect(x.packets()[1].item.content[0].text).toBe("接着聊别的");
  expect(JSON.stringify(x.packets())).not.toMatch(/first-tool|上题结果/);
  x.call.close();
});
