import { detectSpeechLocale } from "./plainTextForSpeech";

type SpeechPort = {
  postMessage(
    request: { op: "speak"; text: string; voice?: number } | { op: "stop" },
  ): Promise<"done" | "stopped" | "unavailable">;
};
function port() {
  return (
    window as Window & {
      webkit?: { messageHandlers?: { octopSpeech?: SpeechPort } };
    }
  ).webkit?.messageHandlers?.octopSpeech;
}

export function stopDesktopSpeech() {
  void port()
    ?.postMessage({ op: "stop" })
    .catch(() => {});
}

// WebKit exposes only compact Mandarin voices to the web speech API on macOS.
// Use the desktop app's own local synthesizer when an enhanced voice is installed.
export function playDesktopSpeech(
  text: string,
  done: () => void,
  fallback: () => void,
  voice = 0,
) {
  const host = port();
  if (!host || text.length > 32000 || detectSpeechLocale(text) !== "zh-CN")
    return false;
  void host
    .postMessage({ op: "speak", text, ...(voice ? { voice } : {}) })
    .then((result) => {
      if (result === "unavailable") fallback();
      else done();
    }, fallback);
  return true;
}
