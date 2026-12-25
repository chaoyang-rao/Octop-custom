import {
  VoicePreferences,
  type Preview,
} from "../../dashboard/src/components/VoiceStage/VoicePreferences";
import {
  preferences,
  speechProfile,
} from "../../dashboard/src/components/VoiceStage/preferences";
import { native, type NativeEvent } from "./bridge";
import VoiceStage, {
  type InputSource,
  type VoiceProps,
} from "../../dashboard/src/components/VoiceStage/VoiceStage";
import zh from "../../dashboard/src/components/VoiceStage/zh.json";

export const petSource =
  (owner: number, expert: string, topic?: string): InputSource =>
  async (signal, events) => {
    const profile = speechProfile(
      preferences(owner),
      expert,
      topic ? [topic] : [],
    );
    const session = crypto.randomUUID();
    function receive(e: Event) {
      const data = (e as CustomEvent<NativeEvent>).detail;
      if (data.type === "wakeStopped") {
        events.close();
        return;
      }
      if (data.contextKey !== session) return;
      switch (data.type) {
        case "wakePartial":
        case "wakeFinal":
          events.text(
            profile.correct(data.text ?? ""),
            data.type === "wakeFinal",
          );
          break;
        case "wakePCM": {
          if (!events.pcm || !data.text || typeof data.data !== "number") break;
          const bytes = Uint8Array.from(atob(data.text), (c) =>
            c.charCodeAt(0),
          );
          events.pcm(
            Float32Array.from(new Int16Array(bytes.buffer), (n) => n / 32768),
            data.data,
          );
          break;
        }
        case "wakeLevel":
          events.level(Number(data.data) || 0);
          break;
        case "wakeError":
          events.error(data.error);
          break;
      }
    }
    window.addEventListener("companion", receive);
    const stop = () => {
      window.removeEventListener("companion", receive);
      void native("stopWake", { session }).catch(() => {});
    };
    signal.addEventListener("abort", stop, { once: true });
    await native("startWake", {
      session,
      realtime: !!events.pcm,
      words: profile.words,
      business: profile.engine !== "legacy",
    });
    events.onFinish?.(async () => {
      const last = await native<string>("finishWake", { session });
      if (last && !signal.aborted) events.text(profile.correct(last), true);
    });
    if (signal.aborted) stop();
  };

const preview: Preview = (text, finish) => {
  let started = false;
  const receive = (event: Event) => {
    const data = (event as CustomEvent<NativeEvent>).detail;
    if (data.type !== "speech") return;
    if (data.data === "started") started = true;
    else if (started) {
      window.removeEventListener("companion", receive);
      finish(true);
    }
  };
  window.addEventListener("companion", receive);
  void native("speak", { voice: 0, text }).catch(() => {
    window.removeEventListener("companion", receive);
    finish(false);
  });
  return () => {
    window.removeEventListener("companion", receive);
    void native("stopSpeaking").catch(() => {});
  };
};
export function PetVoiceSettings({ owner }: { owner: number }) {
  return <VoicePreferences preview={preview} owner={owner} />;
}

export function HandsFree({
  owner,
  topic,
  ...props
}: Omit<VoiceProps, "source" | "labels" | "onStop"> & {
  owner: number;
  topic: string;
}) {
  return (
    <VoiceStage
      {...props}
      realtime={{ owner, topics: topic ? [topic] : [] }}
      labels={zh}
      source={petSource(owner, props.expert, topic)}
      onStop={() => void native("stopSpeaking").catch(() => {})}
    />
  );
}
