import { publicUrl } from "../../utils/publicUrl";
import type { InputEvents } from "./VoiceStage";
import { floatToPcm16 } from "../../utils/pcmCapture";
import type { speechProfile } from "./preferences";
type LocalPort = {
  postMessage: (op: Record<string, unknown>) => Promise<string>;
};
function host() {
  return (
    window as Window & {
      webkit?: { messageHandlers?: { octopRecognition?: LocalPort } };
    }
  ).webkit?.messageHandlers?.octopRecognition;
}
export const hasBusinessInput = () => !!host();
import type { Model, KaldiRecognizer } from "vosk-browser";

// Load the recognizer only after a user gesture. The worker receives PCM locally;
// it does not use the network transcription path of the dictation button.
export const localInput = async (
  signal: AbortSignal,
  events: InputEvents,
  profile: ReturnType<typeof speechProfile>,
) => {
  if (signal.aborted || document.hidden) return;
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia)
    throw new DOMException();
  let model: Model | undefined;
  let recognizer: KaldiRecognizer | undefined;
  const context = events.audio ?? new AudioContext();
  signal.addEventListener(
    "abort",
    () => {
      if (!events.audio) void context.close().catch(() => {});
      recognizer?.remove();
      model?.terminate();
    },
    { once: true },
  );
  await context.resume();
  if (signal.aborted || document.hidden) return;
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    video: false,
  });
  // Stopping capture must not abort the decoder's final dictation flush.
  const capture = new AbortController();
  const options = { signal: capture.signal };
  capture.signal.addEventListener(
    "abort",
    () => {
      stream.getTracks().forEach((track) => track.stop());
    },
    { once: true },
  );
  if (signal.aborted || document.hidden) {
    capture.abort();
    return;
  }
  signal.addEventListener("abort", () => capture.abort(), { once: true });
  const tracks = stream.getAudioTracks();
  const failCapture = () => {
    if (capture.signal.aborted || signal.aborted) return;
    capture.abort();
    events.error();
  };
  for (const track of tracks)
    track.addEventListener("ended", failCapture, options);
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.hidden) {
        capture.abort();
        events.close();
      }
    },
    options,
  );
  const bridge = host();
  let feed: (buffer: AudioBuffer) => void;
  if (bridge && profile.engine !== "legacy") {
    const session = crypto.randomUUID();
    const post = (op: string, data: Record<string, unknown> = {}) =>
      bridge.postMessage({ session, op, ...data });
    signal.addEventListener(
      "abort",
      () => {
        void post("stop").catch(() => {});
      },
      { once: true },
    );
    if ((await post("start", { words: profile.words })) !== "ready")
      throw new DOMException();
    if (signal.aborted) return;
    const receive = (value: string) => {
      if (signal.aborted || !value) return;
      const result = JSON.parse(value);
      if (typeof result.text === "string")
        events.text(profile.correct(result.text), result.final === true);
    };
    let count = 0;
    feed = (buffer) => {
      if (count >= 12) {
        events.error();
        return;
      }
      const samples = floatToPcm16(buffer.getChannelData(0));
      const pcm = btoa(String.fromCharCode(...new Uint8Array(samples.buffer)));
      count++;
      void post("feed", { pcm, rate: buffer.sampleRate })
        .then(receive)
        .catch(() => {
          if (!signal.aborted) events.error();
        })
        .finally(() => {
          count--;
        });
    };
    events.onFinish?.(async () => {
      if (capture.signal.aborted) return;
      capture.abort();
      receive(await post("finish"));
    });
  } else {
    const vosk = await import("vosk-browser");
    if (signal.aborted) return;
    const engine = new vosk.Model(
      new URL(
        publicUrl("offline-voice/vosk-cn-0.22.tar.gz"),
        location.href,
      ).href,
      -1,
    );
    model = engine;
    await new Promise<void>((resolve, reject) => {
      const timer = window.setTimeout(() => reject(new DOMException()), 35000);
      function settle(ok: boolean) {
        window.clearTimeout(timer);
        if (ok) resolve();
        else reject(new DOMException());
      }
      engine.on("load", (msg) => settle(msg.event === "load" && msg.result));
      engine.on("error", () => {
        settle(false);
        events.error();
      });
      signal.addEventListener("abort", () => settle(false), { once: true });
    });
    if (signal.aborted) return;
    recognizer = new engine.KaldiRecognizer(context.sampleRate);
    recognizer.on("partialresult", (msg) => {
      if (msg.event === "partialresult") events.text(msg.result.partial, false);
    });
    recognizer.on("result", (msg) => {
      if (msg.event === "result") events.text(msg.result.text, true);
    });
    recognizer.on("error", () => events.error());

    feed = (buffer) => recognizer?.acceptWaveform(buffer);
  }
  if (capture.signal.aborted) return;
  const input = context.createMediaStreamSource(stream);
  const node = context.createScriptProcessor(4096, 1, 1);
  // WebKit may interrupt a live AudioContext without ending the microphone.
  // Repair only this graph. Silence still produces frames and is never a stall.
  let lastFrame = performance.now();
  let resuming = false;
  const resume = () => {
    if (capture.signal.aborted || signal.aborted || document.hidden || resuming)
      return;
    if (context.state === "closed") return failCapture();
    resuming = true;
    void context
      .resume()
      .catch(() => {})
      .finally(() => {
        resuming = false;
      });
  };
  context.addEventListener(
    "statechange",
    () => {
      if (context.state !== "running") resume();
    },
    options,
  );
  for (const track of tracks) {
    track.addEventListener("mute", resume, options);
    track.addEventListener("unmute", resume, options);
  }
  const monitor = window.setInterval(() => {
    if (document.hidden) return;
    const gap = performance.now() - lastFrame;
    if (gap >= 4000) failCapture();
    else if (gap >= 1000) resume();
  }, 1000);
  capture.signal.addEventListener(
    "abort",
    () => {
      window.clearInterval(monitor);
      node.onaudioprocess = null;
      node.disconnect();
      input.disconnect();
    },
    { once: true },
  );
  node.onaudioprocess = (event) => {
    if (
      capture.signal.aborted ||
      signal.aborted ||
      document.hidden ||
      tracks.every((t) => t.muted)
    )
      return;
    const samples = event.inputBuffer.getChannelData(0);
    if (!samples.length) return;
    lastFrame = performance.now();
    let total = 0;
    for (const sample of samples) total += sample * sample;
    events.level(Math.min(1, Math.sqrt(total / samples.length) * 10));
    events.pcm?.(samples, event.inputBuffer.sampleRate);
    feed(event.inputBuffer);
  };
  input.connect(node);
  node.connect(context.destination);
};
