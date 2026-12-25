import { afterEach, expect, it, vi } from "vitest";
import { playDesktopSpeech, stopDesktopSpeech } from "./desktopSpeech";
afterEach(() => vi.unstubAllGlobals());
it("selects local enhanced speech for Mandarin and stops on interruption", async () => {
  const postMessage = vi.fn().mockResolvedValue("done");
  vi.stubGlobal("webkit", {
    messageHandlers: { octopSpeech: { postMessage } },
  });
  const done = vi.fn(),
    fallback = vi.fn();
  expect(playDesktopSpeech("今天的报表", done, fallback)).toBe(true);
  await Promise.resolve();
  expect(postMessage).toHaveBeenCalledWith({ op: "speak", text: "今天的报表" });
  expect(done).toHaveBeenCalledOnce();
  expect(fallback).not.toHaveBeenCalled();
  stopDesktopSpeech();
  expect(postMessage).toHaveBeenLastCalledWith({ op: "stop" });
  expect(playDesktopSpeech("English", done, fallback)).toBe(false);
});
it("preserves existing playback when the local voice is unavailable", async () => {
  const fallback = vi.fn();
  const postMessage = vi.fn().mockResolvedValue("unavailable");
  vi.stubGlobal("webkit", {
    messageHandlers: { octopSpeech: { postMessage } },
  });
  expect(playDesktopSpeech("中文", vi.fn(), fallback)).toBe(true);
  await Promise.resolve();
  expect(fallback).toHaveBeenCalledOnce();
});
it("passes the same speaker ID to the native reader for a preview and a reply", () => {
  const postMessage = vi.fn().mockResolvedValue("done");
  vi.stubGlobal("webkit", {
    messageHandlers: { octopSpeech: { postMessage } },
  });
  for (const text of ["试听", "回答"])
    playDesktopSpeech(text, vi.fn(), vi.fn(), 52);
  expect(postMessage.mock.calls.map((c) => c[0].voice)).toEqual([52, 52]);
});
