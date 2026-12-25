import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { localInput } from "./localInput";
import { preferences, speechProfile } from "./preferences";
import type { InputEvents } from "./VoiceStage";

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function start(ownAudio = false) {
  const track = Object.assign(new EventTarget(), {
    muted: false,
    stop: vi.fn(),
  });
  const getUserMedia = vi.fn(async () => ({
    getTracks: () => [track],
    getAudioTracks: () => [track],
  }));
  const input = { connect: vi.fn(), disconnect: vi.fn() };
  const node = {
    connect: vi.fn(),
    disconnect: vi.fn(),
    onaudioprocess: null as ((event: unknown) => void) | null,
  };
  const context = Object.assign(new EventTarget(), {
    state: "running",
    resume: vi.fn(async () => {}),
    close: vi.fn(async () => {}),
    createMediaStreamSource: () => input,
    createScriptProcessor: () => node,
  });
  vi.stubGlobal("isSecureContext", true);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  vi.stubGlobal(
    "AudioContext",
    vi.fn(() => context),
  );
  const postMessage = vi.fn(
    async ({ op }: { op: string }): Promise<string> =>
      op === "start" ? "ready" : "",
  );
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRecognition: { postMessage } },
  });
  let finish: (() => Promise<void>) | undefined;
  const controller = new AbortController();
  const events: InputEvents = {
    ...(!ownAudio && { audio: context as unknown as AudioContext }),
    onFinish: (fn) => {
      finish = fn;
    },
    level: vi.fn(),
    text: vi.fn(),
    pcm: vi.fn(),
    error: vi.fn(),
    close: vi.fn(),
  };
  await localInput(
    controller.signal,
    events,
    speechProfile(preferences(), "小通"),
  );
  const process = node.onaudioprocess;
  const frame = () =>
    process?.({
      inputBuffer: {
        getChannelData: () => new Float32Array(256),
        sampleRate: 48000,
      },
    });
  return {
    controller,
    context,
    track,
    getUserMedia,
    node,
    input,
    events,
    postMessage,
    finish,
    frame,
  };
}

it.each(["interrupted", "suspended"])(
  "resumes %s WebKit audio and continues receiving silent frames on one stream",
  async (state) => {
    const x = await start();
    x.frame();
    x.context.state = state;
    x.context.dispatchEvent(new Event("statechange"));
    expect(x.context.resume).toHaveBeenCalledTimes(2);
    x.context.state = "running";
    for (let i = 0; i < 6; i++) {
      await vi.advanceTimersByTimeAsync(800);
      x.frame();
    }
    expect(x.events.error).not.toHaveBeenCalled();
    expect(x.events.pcm).toHaveBeenCalledTimes(7);
    expect(x.getUserMedia).toHaveBeenCalledOnce();
    x.controller.abort();
    expect(x.context.close).not.toHaveBeenCalled();
  },
);

it("recovers a short mute before the stall deadline without requesting new media", async () => {
  const x = await start();
  x.track.muted = true;
  x.track.dispatchEvent(new Event("mute"));
  await vi.advanceTimersByTimeAsync(2700);
  x.track.muted = false;
  x.track.dispatchEvent(new Event("unmute"));
  x.frame();
  await vi.advanceTimersByTimeAsync(1700);
  x.frame();
  expect(x.events.pcm).toHaveBeenCalledTimes(2);
  expect(x.events.error).not.toHaveBeenCalled();
  expect(x.getUserMedia).toHaveBeenCalledOnce();
  x.controller.abort();
});

it("does not mistake a muted track's empty stream for live input, and reports a persistent stall once", async () => {
  const x = await start();
  x.track.muted = true;
  x.context.resume.mockImplementation(() => new Promise<void>(() => {}));
  x.track.dispatchEvent(new Event("mute"));
  for (let i = 0; i < 6; i++) {
    x.frame();
    await vi.advanceTimersByTimeAsync(1000);
  }
  expect(x.context.resume).toHaveBeenCalledTimes(2);
  expect(x.events.pcm).not.toHaveBeenCalled();
  expect(x.events.error).toHaveBeenCalledOnce();
  expect(x.track.stop).toHaveBeenCalledOnce();
  expect(x.input.disconnect).toHaveBeenCalledOnce();
  expect(x.node.onaudioprocess).toBeNull();
  x.controller.abort();
});

it("bounds silent graph failures even without a state event or successful resume", async () => {
  const x = await start();
  x.context.resume.mockRejectedValue(new DOMException());
  await vi.advanceTimersByTimeAsync(5100);
  expect(x.track.stop).toHaveBeenCalledOnce();
  expect(x.events.error).toHaveBeenCalledOnce();
  expect(x.getUserMedia).toHaveBeenCalledOnce();
  x.controller.abort();
});

it.each(["hide", "abort"])(
  "never restarts capture after %s",
  async (action) => {
    const x = await start();
    if (action === "abort") x.controller.abort();
    else {
      vi.spyOn(document, "hidden", "get").mockReturnValue(true);
      document.dispatchEvent(new Event("visibilitychange"));
      expect(x.events.close).toHaveBeenCalledOnce();
    }
    x.context.state = "interrupted";
    x.context.dispatchEvent(new Event("statechange"));
    x.track.dispatchEvent(new Event("unmute"));
    x.frame();
    await vi.advanceTimersByTimeAsync(6000);
    expect(x.context.resume).toHaveBeenCalledOnce();
    expect(x.track.stop).toHaveBeenCalledOnce();
    expect(x.events.pcm).not.toHaveBeenCalled();
    expect(x.events.error).not.toHaveBeenCalled();
    x.controller.abort();
  },
);

it("stops capture while allowing the final ordinary dictation flush to finish", async () => {
  const x = await start(true);
  let resolve!: (s: string) => void;
  x.postMessage.mockImplementationOnce(
    () =>
      new Promise<string>((r) => {
        resolve = r;
      }),
  );
  const closing = x.finish!();
  x.track.dispatchEvent(new Event("ended"));
  await vi.advanceTimersByTimeAsync(6000);
  expect(x.track.stop).toHaveBeenCalledOnce();
  expect(x.events.error).not.toHaveBeenCalled();
  resolve(JSON.stringify({ text: "负利润", final: true }));
  await closing;
  expect(x.events.text).toHaveBeenCalledExactlyOnceWith("负利润", true);
  x.controller.abort();
  expect(x.context.close).toHaveBeenCalledOnce();
});
