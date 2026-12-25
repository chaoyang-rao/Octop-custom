import { useEffect, useRef, useState } from "react";
import type { InputSource } from "./VoiceStage";

// Hold the exact composer, account and draft that started this session.
// Late decoder results must never be appended to a different conversation.
export function useBusinessDictation(
  scope: string,
  text: string,
  apply: (text: string) => void,
  fail: () => void,
) {
  const latest = useRef({ scope, text, apply, fail });
  latest.current = { scope, text, apply, fail };
  const live = useRef<{
    controller: AbortController;
    finish?: () => Promise<void>;
    closing?: boolean;
  }>();
  const [recording, setRecording] = useState(false);
  function cancel() {
    const active = live.current;
    if (!active) return;
    live.current = undefined;
    active.controller.abort();
    setRecording(false);
  }
  useEffect(() => {
    const hide = () => {
      if (document.hidden) cancel();
    };
    document.addEventListener("visibilitychange", hide);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      cancel();
    };
  }, [scope]);
  async function stop() {
    const active = live.current;
    if (!active || active.closing) return;
    active.closing = true;
    try {
      await active.finish?.();
    } catch {
      if (active === live.current) latest.current.fail();
    } finally {
      if (active === live.current) cancel();
    }
  }
  async function start(source: InputSource) {
    if (live.current) return;
    const controller = new AbortController();
    live.current = { controller };
    let confirmed = "";
    let last = text;
    const current = () =>
      live.current?.controller === controller && latest.current.scope === scope;
    const error = () => {
      if (current()) {
        cancel();
        latest.current.fail();
      }
    };
    setRecording(true);
    try {
      await source(controller.signal, {
        level: () => {},
        onFinish: (finish) => {
          if (live.current?.controller === controller)
            live.current.finish = finish;
        },
        text: (piece, final) => {
          if (!current()) return;
          if (latest.current.text !== last) {
            cancel();
            return;
          }
          const draft = [confirmed, piece.trim()].filter(Boolean).join(" ");
          if (final) confirmed = draft;
          last = [text.trim(), draft].filter(Boolean).join(" ");
          latest.current.text = last;
          latest.current.apply(last);
        },
        error,
        close: () => {
          if (current()) cancel();
        },
      });
    } catch {
      error();
    }
  }
  return { recording, start, stop, cancel };
}
