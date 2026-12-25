import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import VoiceStage, { type VoiceProps, type InputEvents } from "./VoiceStage";
import zh from "./zh.json";
import en from "./en.json";
import { QwenCall } from "./qwen";
vi.mock("./Particles", () => ({ Particles: () => null }));
let events: InputEvents;
let token: AbortSignal;
const props: VoiceProps = {
  labels: zh,
  blocked: false,
  disabled: false,
  expert: "小通",
  speaking: false,
  thread: "one",
  source: vi.fn(async (signal, callback) => {
    events = callback;
    token = signal;
  }),
  onSpeak: vi.fn(),
  onSend: vi.fn(),
  onChange: vi.fn(),
  onStop: vi.fn(),
};
beforeEach(() => {
  vi.clearAllMocks();
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
const button = (name: string) => screen.getByRole("button", { name });
async function enter(p = props) {
  const view = render(<VoiceStage {...p} />);
  expect(props.source).not.toHaveBeenCalled();
  fireEvent.click(button("语音对话"));
  const dialog = screen.getByRole("dialog");
  expect(dialog).toBeVisible();
  expect(dialog.textContent).toBe("");
  expect(dialog.querySelectorAll("button")).toHaveLength(3);
  expect(props.source).toHaveBeenCalledOnce();
  await waitFor(() =>
    expect(dialog).toHaveAttribute("data-phase", "listening"),
  );
  return view;
}
it("enters the full dialog and returns a spoken reply only to the new turn", async () => {
  const view = await enter({ ...props, thread: null });

  act(() => events.text("查 订单", false));
  expect(props.onSend).not.toHaveBeenCalled();
  act(() => events.text("查订单", true));
  expect(props.onSend).toHaveBeenCalledWith("查订单");
  view.rerender(<VoiceStage {...props} blocked />);
  expect(screen.getByRole("dialog")).toHaveAttribute("data-phase", "thinking");
  act(() => events.text("你好小通不要发送", true));
  expect(props.onSend).toHaveBeenCalledTimes(1);
  view.rerender(<VoiceStage {...props} reply="共三单" />);
  expect(props.onSpeak).toHaveBeenCalledWith("共三单");
  view.rerender(<VoiceStage {...props} reply="共三单" speaking />);
  act(() => events.text("等一下", false));
  expect(props.onStop).toHaveBeenCalledOnce();
  view.rerender(<VoiceStage {...props} reply="共三单" />);
  act(() => events.text("等一下 只看今天", true));
  expect(props.onSend).toHaveBeenLastCalledWith("只看今天");
  fireEvent.click(button("结束对话"));
  expect(token.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
});
it("stops capture and rejects late events after a thread change", async () => {
  const view = await enter();
  view.rerender(<VoiceStage {...props} thread="other" />);
  expect(token.aborted).toBe(true);
  act(() => events.text("你好小通发送", true));
  expect(props.onSend).not.toHaveBeenCalled();
});
it("cannot answer an approval or send a draft", async () => {
  const view = await enter();
  view.rerender(<VoiceStage {...props} disabled />);
  expect(token.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(props.onSend).not.toHaveBeenCalled();
});
it("cancels capture on hide and recovers from permission failures", async () => {
  const view = await enter();
  act(() => events.error("未授权"));
  expect(token.aborted).toBe(true);
  fireEvent.click(button("重新连接"));
  await waitFor(() =>
    expect(screen.getByRole("dialog")).toHaveAttribute(
      "data-phase",
      "listening",
    ),
  );
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  expect(token.aborted).toBe(true);
  view.unmount();
});

it("accepts a question without a wake word even after a long local pause", async () => {
  const view = await enter();
  const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 140_000);
  act(() => events.text("查汇", false));
  expect(screen.getByRole("status")).toHaveTextContent("查汇");
  expect(props.onSend).not.toHaveBeenCalled();
  act(() => events.text("查汇总", true));
  expect(props.onSend).toHaveBeenCalledWith("查汇总");
  later.mockRestore();
  view.unmount();
});
it("mutes, resumes and discards the old microphone session", async () => {
  const view = await enter();
  const stale = events;
  fireEvent.click(button("关闭麦克风"));
  expect(token.aborted).toBe(true);
  fireEvent.click(button("恢复麦克风"));
  await waitFor(() => expect(button("关闭麦克风")).toBeEnabled());
  act(() => stale.text("来自上次录音", true));
  expect(props.onSend).not.toHaveBeenCalled();
  view.unmount();
});

it("listens for two minutes and reopens on direct speech without replaying standby audio", async () => {
  const ids: string[] = [];
  const packets: string[] = [];
  const replies = new Map<string, object[]>();
  const postMessage = vi.fn(
    async ({
      op,
      session,
      packet,
    }: {
      op: string;
      session: string;
      packet?: string;
    }) => {
      if (op === "status") return { voice: "Maia", configured: true, spent: 0 };
      if (op === "open") {
        ids.push(session);
        replies.set(session, [
          { type: "session.created" },
          { type: "session.updated" },
        ]);
      }
      if (op === "read")
        return replies.get(session)?.shift() ?? new Promise(() => {});
      if (op === "send") packets.push(JSON.parse(packet!).type);
      return true;
    },
  );
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  vi.stubGlobal(
    "AudioContext",
    class {
      async resume() {}
      async close() {}
    },
  );
  vi.useFakeTimers();
  try {
    const view = render(<VoiceStage {...props} realtime={{ owner: 1 }} />);
    await act(async () => {
      fireEvent.click(button("语音对话"));
    });
    expect(ids).toHaveLength(1);
    await act(async () => {
      events.pcm?.(new Float32Array(960), 48000);
    });
    expect(packets).toContain("input_audio_buffer.append");
    await act(async () => {
      vi.advanceTimersByTime(119999);
    });
    expect(screen.getByRole("dialog")).toHaveAttribute(
      "data-phase",
      "listening",
    );
    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(screen.getByRole("dialog")).toHaveAttribute("data-phase", "standby");
    const count = postMessage.mock.calls.length;
    act(() => {
      events.pcm?.(new Float32Array(960), 48000);
      events.text("接着", false);
    });
    expect(postMessage).toHaveBeenCalledTimes(count);
    await act(async () => {
      events.text("接着讲", true);
    });
    expect(screen.getByRole("status")).toHaveTextContent("接着讲");
    expect(new Set(ids).size).toBe(2);
    expect(
      packets.filter((type) => type === "conversation.item.create"),
    ).toHaveLength(1);
    expect(
      packets.filter((type) => type === "input_audio_buffer.append"),
    ).toHaveLength(1);
    fireEvent.click(button("结束对话"));
    expect(token.aborted).toBe(true);
    expect(
      postMessage.mock.calls.filter(([p]) => p.op === "close"),
    ).toHaveLength(2);
    view.unmount();
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("shows local interim speech, accepts an identical answer with a new id and clears on pause", async () => {
  const first = { ...props, reply: "三单", replyId: "one" };
  const view = await enter(first);
  act(() => events.text("有几", false));
  expect(screen.getByRole("status")).toHaveTextContent("有几");
  act(() => events.text("有几单", true));
  view.rerender(<VoiceStage {...first} blocked />);
  view.rerender(<VoiceStage {...first} replyId="two" />);
  expect(screen.getByRole("status")).toHaveTextContent("三单");
  expect(props.onSpeak).toHaveBeenCalledExactlyOnceWith("三单");
  fireEvent.click(button("关闭麦克风"));
  expect(screen.queryByRole("status")).toBeNull();
  view.unmount();
});

it("accepts a late expert reply once after busy clears, without reading the previous turn", async () => {
  const packets: { type: string; item?: { output: string } }[] = [];
  const incoming: object[] = [
    { type: "session.created" },
    { type: "session.updated" },
    { type: "input_audio_buffer.committed", item_id: "turn" },
    {
      type: "conversation.item.input_audio_transcription.completed",
      item_id: "turn",
      transcript: "上次说的偏好是什么？",
    },
    {
      type: "response.done",
      response: {
        id: "memory",
        status: "completed",
        output: [
          { type: "function_call", call_id: "query", name: "ask_octop" },
        ],
      },
    },
  ];
  const postMessage = async ({
    op,
    packet,
  }: {
    op: string;
    packet?: string;
  }) => {
    if (op === "status") return { voice: "Maia", configured: true, spent: 0 };
    if (op === "read") return incoming.shift() ?? new Promise(() => {});
    if (op === "send") packets.push(JSON.parse(packet!));
    return true;
  };
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  vi.stubGlobal(
    "AudioContext",
    class {
      async resume() {}
      async close() {}
    },
  );
  vi.useFakeTimers();
  try {
    const first = {
      ...props,
      reply: "此前回答",
      replyId: "previous",
      realtime: { owner: 1, primary: true },
    };
    const view = render(<VoiceStage {...first} />);
    await act(async () => {
      fireEvent.click(button("语音对话"));
    });
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith(
      "上次说的偏好是什么？",
    );
    view.rerender(<VoiceStage {...first} blocked />);
    view.rerender(<VoiceStage {...first} />);
    act(() => {
      vi.advanceTimersByTime(420);
    });
    expect(packets).toHaveLength(1);
    view.rerender(<VoiceStage {...first} reply="先听结论" replyId="current" />);
    act(() => {
      vi.advanceTimersByTime(900);
    });
    expect(packets.filter((p) => p.item).map((p) => p.item?.output)).toEqual([
      "先听结论",
    ]);
    expect(packets.filter((p) => p.type === "response.create")).toHaveLength(1);
    view.unmount();
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

const cloudProps = { ...props, realtime: { owner: 1, primary: true } };
async function openCloud(
  unavailable = false,
  initial: VoiceProps = cloudProps,
) {
  const calls: ConstructorParameters<typeof QwenCall>[2][] = [];
  const start = vi
    .spyOn(QwenCall.prototype, "start")
    .mockImplementation(async function (this: QwenCall) {
      calls.push(this["hooks"]);
      this["hooks"].state("listening");
    });
  const close = vi
    .spyOn(QwenCall.prototype, "close")
    .mockImplementation(() => {});
  const result = vi
    .spyOn(QwenCall.prototype, "result")
    .mockImplementation(() => {});
  const postMessage = vi.fn(async () => {
    if (unavailable) throw new Error("private host error");
    return { configured: true, voice: "Maia", spent: 0 };
  });
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  vi.stubGlobal(
    "AudioContext",
    class {
      async resume() {}
      async close() {}
    },
  );
  const view = render(<VoiceStage {...initial} />);
  await act(async () => {
    fireEvent.click(button(zh.entry));
  });
  return { view, calls, close, result, start };
}
it("keeps one context through idle wake, manual retry and microphone pause, then resets on hangup", async () => {
  const { view, calls } = await openCloud();
  const original = calls[0].context!;
  original.remember("本次示例代号是海棠", "好的");
  act(() => calls[0].idle());
  act(() => events.text("继续", false));
  expect(calls).toHaveLength(1);
  act(() => events.text("继续说下去", true));
  expect(calls[1].context).toBe(original);
  act(() => calls[1].error(false, "network"));
  await act(async () => {
    fireEvent.click(button(zh.retry));
  });
  expect(calls[2].context).toBe(original);
  fireEvent.click(button(zh.mute));
  await act(async () => {
    fireEvent.click(button(zh.resume));
  });
  expect(calls[3].context).toBe(original);
  expect(calls[3].context?.instructions()).toContain("海棠");
  fireEvent.click(button(zh.stop));
  expect(original.instructions()).toBe("");
  await act(async () => {
    fireEvent.click(button(zh.entry));
  });
  expect(calls[4].context).toBeDefined();
  expect(calls[4].context).not.toBe(original);
  expect(calls[4].context?.instructions()).toBe("");
  expect(props.onSend).not.toHaveBeenCalled();
  view.unmount();
});
it("binds the first expert thread without losing context and clears it on a real switch", async () => {
  const { view, calls } = await openCloud(false, {
    ...cloudProps,
    thread: null,
  });
  const original = calls[0].context!;
  const clear = vi.spyOn(original, "clear");
  act(() => {
    expect(calls[0].ask("核对昨天的数据")).toBe(true);
  });
  view.rerender(<VoiceStage {...cloudProps} blocked />);
  view.rerender(
    <VoiceStage {...cloudProps} reply="昨天三单" replyId="answer" />,
  );
  act(() => calls[0].idle());
  act(() => events.text("你好小通", true));
  expect(calls[1].context).toBe(original);
  expect(clear).not.toHaveBeenCalled();
  view.rerender(<VoiceStage {...cloudProps} thread="two" />);
  expect(clear).toHaveBeenCalledOnce();
  expect(screen.queryByRole("dialog")).toBeNull();
  view.unmount();
});
it.each(["pause", "retry"])(
  "keeps context if the first pending thread binds during %s",
  async (action) => {
    const initial = { ...cloudProps, thread: null };
    const { view, calls } = await openCloud(false, initial);
    act(() => {
      expect(calls[0].ask("查一条测试数据")).toBe(true);
    });
    view.rerender(<VoiceStage {...initial} blocked />);
    if (action === "pause") fireEvent.click(button(zh.mute));
    else act(() => calls[0].error(false, "network"));
    view.rerender(<VoiceStage {...cloudProps} blocked />);
    view.rerender(<VoiceStage {...cloudProps} />);
    await act(async () => {
      fireEvent.click(button(action === "pause" ? zh.resume : zh.retry));
    });
    expect(calls[1].context).toBe(calls[0].context);
    expect(props.onSend).toHaveBeenCalledOnce();
    view.unmount();
  },
);
it("keeps the caption and the pending expert turn intact until reconnection succeeds", async () => {
  const { view, calls, start, result } = await openCloud();
  const active = calls[0];
  act(() => {
    active.caption?.("user", "核对负利润");
    expect(active.ask("核对负利润")).toBe(true);
  });
  view.rerender(<VoiceStage {...cloudProps} blocked />);
  act(() => active.retry?.(1, "network"));
  expect(screen.getByText("正在重连 1/3")).toBeVisible();
  expect(screen.getByText("核对负利润")).toBeVisible();
  expect(screen.getByRole("dialog").querySelectorAll("button")).toHaveLength(3);
  act(() => active.retry?.(2, "timeout"));
  expect(screen.getByText("正在重连 2/3")).toBeVisible();
  expect(active.ask("不要重复提交")).toBe(false);
  view.rerender(<VoiceStage {...cloudProps} reply="本轮结果" replyId="new" />);
  expect(result).toHaveBeenCalledExactlyOnceWith("本轮结果");
  act(() => active.retry?.(0, "ok"));
  expect(screen.queryByText(/正在重连/)).not.toBeInTheDocument();
  expect(screen.getByText("核对负利润")).toBeVisible();
  expect(start).toHaveBeenCalledOnce();
  expect(props.onSend).toHaveBeenCalledExactlyOnceWith("核对负利润");
  view.unmount();
});
it.each([
  "pause",
  "hangup",
  "hide",
  "pagehide",
  "owner",
  "expert",
  "topic",
  "unmount",
])(
  "ends cloud retries on %s and ignores callbacks from the old call",
  async (action) => {
    const { view, calls, close } = await openCloud();
    const first = calls[0],
      firstToken = token;
    const clear = vi.spyOn(first.context!, "clear");
    act(() => first.retry?.(1, "network"));
    if (action === "pause") {
      fireEvent.click(button(zh.mute));
      expect(screen.queryByText(/正在重连/)).toBeNull();
      await act(async () => {
        fireEvent.click(button(zh.resume));
      });
      expect(calls).toHaveLength(2);
    } else if (action === "hangup") fireEvent.click(button(zh.stop));
    else if (action === "hide") {
      vi.spyOn(document, "hidden", "get").mockReturnValue(true);
      fireEvent(document, new Event("visibilitychange"));
    } else if (action === "pagehide") fireEvent(window, new Event("pagehide"));
    else if (action === "owner")
      view.rerender(
        <VoiceStage {...cloudProps} realtime={{ owner: 2, primary: true }} />,
      );
    else if (action === "expert")
      view.rerender(<VoiceStage {...cloudProps} expert="另一个专家" />);
    else if (action === "topic")
      view.rerender(
        <VoiceStage
          {...cloudProps}
          realtime={{ ...cloudProps.realtime, topics: ["配件"] }}
        />,
      );
    else view.unmount();
    expect(clear).toHaveBeenCalledTimes(action === "pause" ? 0 : 1);
    expect(firstToken.aborted).toBe(true);
    expect(close).toHaveBeenCalledOnce();
    act(() => {
      first.retry?.(2, "network");
      first.caption?.("assistant", "旧会话");
      first.error(false, "timeout");
      expect(first.ask("旧会话")).toBe(false);
    });
    expect(screen.queryByText(/正在重连|旧会话/)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(props.onSend).not.toHaveBeenCalled();
    if (action === "pause") expect(button(zh.mute)).toBeEnabled();
    else expect(screen.queryByRole("dialog")).toBeNull();
    view.unmount();
  },
);
it("reports a keychain read error before opening the microphone", async () => {
  const { view, start } = await openCloud(true);
  expect(screen.getByRole("alert")).toHaveTextContent(
    zh.connectionErrors.keychain,
  );
  expect(screen.queryByText(/private host/)).toBeNull();
  expect(props.source).not.toHaveBeenCalled();
  expect(start).not.toHaveBeenCalled();
  view.unmount();
});
it.each([
  ...Object.entries(zh.connectionErrors),
  ["unknown", zh.cloudError],
  ["arbitrary upstream detail", zh.cloudError],
  ["budget", zh.budget],
])(
  "replaces retry progress with a safe message on %s",
  async (reason, message) => {
    const { view, calls } = await openCloud();
    act(() => calls[0].retry?.(3, "service"));
    act(() => calls[0].error(false, reason));
    expect(token.aborted).toBe(true);
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByText(/正在重连/)).toBeNull();
    expect(button(zh.retry)).toBeEnabled();
    view.unmount();
  },
);
it("keeps the same connection error keys in both locales", () => {
  expect(Object.keys(zh.connectionErrors).sort()).toEqual(
    Object.keys(en.connectionErrors).sort(),
  );
});
