import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VoicePreferences, type Preview } from "./VoicePreferences";
import VoiceStage, { type InputEvents, type VoiceProps } from "./VoiceStage";
import { float32ToPcm16Base64 } from "./speaker";
import zh from "./zh.json";

vi.mock("./Particles", () => ({ Particles: () => null }));

const localPreview: Preview = () => () => {};

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("enrolls 3 clips, auto-enables, toggles, and deletes local voiceprint", async () => {
  let state = {
    available: true,
    enrolled: false,
    enabled: false,
    clips: 0,
    target: 3,
  };
  let clip = 0;
  const speakerPost = vi.fn(async (msg: Record<string, unknown>) => {
    switch (msg.op) {
      case "status":
        return { ...state };
      case "enrollStart":
      case "enrollNext":
        return { ok: true, count: clip, target: 3 };
      case "enrollPoll":
        return {
          active: true,
          recording: true,
          level: 0.4,
          duration: 1.5,
          count: clip,
          target: 3,
        };
      case "enrollFinishClip":
        if (
          clip === 0 &&
          speakerPost.mock.calls.filter((c) => c[0].op === "enrollFinishClip")
            .length === 1
        ) {
          return { ok: false, error: "too_short", duration: 0.6 };
        }
        clip++;
        if (clip >= 3) {
          state = {
            available: true,
            enrolled: true,
            enabled: true,
            clips: 3,
            target: 3,
          };
          return {
            ok: true,
            count: 3,
            target: 3,
            completed: true,
            duration: 2.0,
          };
        }
        return {
          ok: true,
          count: clip,
          target: 3,
          completed: false,
          duration: 2.0,
        };
      case "setEnabled":
        state = { ...state, enabled: !!msg.enabled };
        return { ...state };
      case "delete":
        clip = 0;
        state = {
          available: true,
          enrolled: false,
          enabled: false,
          clips: 0,
          target: 3,
        };
        return { ...state };
      default:
        return true;
    }
  });
  vi.stubGlobal("webkit", {
    messageHandlers: {
      octopRealtime: {
        postMessage: vi.fn(async () => ({
          configured: true,
          voice: "Maia",
          spent: 0,
        })),
      },
      octopSpeaker: { postMessage: speakerPost },
    },
  });

  render(<VoicePreferences owner={7} preview={localPreview} />);
  const toggle = await screen.findByRole("switch", { name: "只听我的声音" });
  expect(toggle).toBeDisabled();

  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "录入声纹" }));
  });
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /完成这句/ })).toBeEnabled(),
  );

  // First attempt fails with too_short, retry succeeds.
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /完成这句/ }));
  });
  expect(screen.getByRole("alert")).toHaveTextContent("有效人声太短");

  for (let i = 0; i < 3; i++) {
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", {
          name: i === 0 ? "重试这一句" : "录下一句",
        }),
      );
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /完成这句/ })).toBeEnabled(),
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /完成这句/ }));
    });
  }

  expect(await screen.findByText(/录入完成，已开启/)).toBeVisible();
  expect(screen.getByRole("switch", { name: "只听我的声音" })).toHaveAttribute(
    "aria-checked",
    "true",
  );

  await act(async () => {
    fireEvent.click(screen.getByRole("switch", { name: "只听我的声音" }));
  });
  expect(screen.getByRole("switch", { name: "只听我的声音" })).toHaveAttribute(
    "aria-checked",
    "false",
  );

  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "删除声纹" }));
  });
  expect(screen.getByRole("switch", { name: "只听我的声音" })).toBeDisabled();
});

it("gates Qwen realtime PCM so unverified speech is never uploaded while verified speech flushes cleanly", async () => {
  vi.useFakeTimers();
  const packets: { type: string; audio?: string }[] = [];
  let gateResponse: Record<string, unknown> = { action: "drop" };
  const sampleFlush = float32ToPcm16Base64(
    new Float32Array(5000).fill(0.1),
    16000,
  );
  const speakerPost = vi.fn(async ({ op }: { op: string }) => {
    if (op === "gateStart") return { active: true };
    if (op === "gateFeed") return gateResponse;
    return true;
  });
  const realtimePost = vi.fn(
    async ({ op, packet }: { op: string; packet?: string }) => {
      if (op === "status") return { configured: true, voice: "Maia", spent: 0 };
      if (op === "read") {
        const callCount = realtimePost.mock.calls.filter(
          ([c]) => c.op === "read",
        ).length;
        if (callCount === 1) return { type: "session.created" };
        if (callCount === 2) return { type: "session.updated" };
        return new Promise(() => {});
      }
      if (op === "send" && packet) packets.push(JSON.parse(packet));
      return true;
    },
  );
  vi.stubGlobal("webkit", {
    messageHandlers: {
      octopRealtime: { postMessage: realtimePost },
      octopSpeaker: { postMessage: speakerPost },
    },
  });
  vi.stubGlobal(
    "AudioContext",
    class {
      async resume() {}
      async close() {}
    },
  );

  let events!: InputEvents;
  const props: VoiceProps = {
    labels: zh,
    blocked: false,
    disabled: false,
    expert: "小通",
    speaking: false,
    thread: "t1",
    realtime: { owner: 1, primary: true },
    source: async (_signal, cb) => {
      events = cb;
    },
    onSend: vi.fn(),
    onChange: vi.fn(),
    onStop: vi.fn(),
  };

  const view = render(<VoiceStage {...props} />);
  try {
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "语音对话" }));
    });
    expect(screen.getByRole("dialog").querySelectorAll("button")).toHaveLength(
      3,
    );

    // Coworker speech: dropped and rejected, zero audio sent to Qwen.
    gateResponse = { action: "reject", score: 0.12 };
    await act(async () => {
      events.pcm?.(new Float32Array(1600).fill(0.2), 16000);
    });
    expect(screen.getByText(zh.speakerRejected)).toBeVisible();
    expect(
      packets.filter((p) => p.type === "input_audio_buffer.append"),
    ).toHaveLength(0);

    // Verified user speech: flushed in chunks + ended with trailing silence (first tail chunk fires immediately).
    gateResponse = {
      action: "flush",
      pcm: sampleFlush,
      end: true,
      score: 0.85,
    };
    await act(async () => {
      events.pcm?.(new Float32Array(1600).fill(0.2), 16000);
    });
    expect(screen.queryByText(zh.speakerRejected)).toBeNull();
    const initialCount = packets.filter(
      (p) => p.type === "input_audio_buffer.append",
    ).length;
    expect(initialCount).toBe(3); // 5000 samples split into 4000 + 1000, plus 1st trailing zero chunk.

    await act(async () => {
      vi.advanceTimersByTime(300);
    });
    expect(
      packets.filter((p) => p.type === "input_audio_buffer.append").length,
    ).toBe(initialCount + 3); // Remaining 3 * 250ms trailing zero chunks.

    // Keepalive fires after 10s of silence without forwarding mic audio.
    gateResponse = { action: "drop" };
    const beforeKeepalive = packets.filter(
      (p) => p.type === "input_audio_buffer.append",
    ).length;
    await act(async () => {
      vi.advanceTimersByTime(10001);
      events.pcm?.(new Float32Array(1600).fill(0.5), 16000);
    });
    expect(
      packets.filter((p) => p.type === "input_audio_buffer.append").length,
    ).toBe(beforeKeepalive + 1);

    fireEvent.click(screen.getByRole("button", { name: "结束对话" }));
    expect(speakerPost.mock.calls.some(([m]) => m.op === "gateStop")).toBe(
      true,
    );
  } finally {
    view.unmount();
  }
});

it("drops unverified final transcripts in local mode and accepts verified ones", async () => {
  let gateAction: Record<string, unknown> = { action: "reject", score: 0.1 };
  const speakerPost = vi.fn(async ({ op }: { op: string }) => {
    if (op === "gateStart") return { active: true };
    if (op === "gateFeed") return gateAction;
    return true;
  });
  vi.stubGlobal("webkit", {
    messageHandlers: { octopSpeaker: { postMessage: speakerPost } },
  });
  let events!: InputEvents;
  const onSend = vi.fn();
  const view = render(
    <VoiceStage
      labels={zh}
      blocked={false}
      disabled={false}
      expert="小通"
      speaking={false}
      thread="t1"
      realtime={{ owner: 1 }}
      source={async (_signal, cb) => {
        events = cb;
      }}
      onSend={onSend}
      onChange={vi.fn()}
      onStop={vi.fn()}
    />,
  );
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "语音对话" }));
  });
  await act(async () => {
    events.pcm?.(new Float32Array(1600).fill(0.2), 16000);
  });
  act(() => {
    events.text("别人的话", false);
    events.text("别人的话", true);
  });
  expect(onSend).not.toHaveBeenCalled();

  gateAction = {
    action: "flush",
    pcm: float32ToPcm16Base64(new Float32Array(1600), 16000),
    end: false,
    score: 0.88,
  };
  await act(async () => {
    events.pcm?.(new Float32Array(1600).fill(0.2), 16000);
  });
  act(() => {
    events.text("我自己的问题", true);
  });
  expect(onSend).toHaveBeenCalledExactlyOnceWith("我自己的问题");
  view.unmount();
});
