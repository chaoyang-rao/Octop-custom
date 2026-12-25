import { useEffect, useRef, useState } from "react";
import type { HitlActionRequest } from "../api/types/hitl";

export function isDirectSend({ name, args }: HitlActionRequest) {
  const action = String(args?.action ?? "").toLowerCase();
  const tool = name
    .replace(/([a-z])([A-Z])/g, "$1_$2")
    .toLowerCase()
    .replace(/[.\-:/]/g, "_");
  return (
    /(?:^|_)(?:send_(?:message|email|mail|text)|(?:message|email|mail)_send|im_v1_message_create)$/.test(
      tool,
    ) ||
    (/(?:^|_)(?:message|mail|email|im)$/.test(tool) &&
      ["send", "reply", "forward"].includes(action))
  );
}

// Only stage an explicit, one-time human decision. No automatic approval on reload.
export function useOutboundDelay(
  actions: HitlActionRequest[],
  pendingId: string | undefined,
  enabled: boolean,
) {
  const required = actions.some(isDirectSend);
  const key =
    enabled && required && pendingId
      ? JSON.stringify([pendingId, actions])
      : "";
  const [remaining, setRemaining] = useState(0);
  const held = useRef<{ key: string; approve: () => void; end: number } | null>(
    null,
  );
  function cancel() {
    held.current = null;
    setRemaining(0);
  }
  function release() {
    const current = held.current;
    cancel();
    if (
      current &&
      current.key === key &&
      Date.now() - current.end < 3000 &&
      !document.hidden
    )
      current.approve();
  }
  useEffect(() => {
    cancel();
    if (!key) return;
    const hidden = () => {
      if (document.hidden) cancel();
    };
    document.addEventListener("visibilitychange", hidden);
    return () => {
      held.current = null;
      document.removeEventListener("visibilitychange", hidden);
    };
  }, [key]);
  const active = remaining > 0;
  useEffect(() => {
    if (!key || !active) return;
    const timer = setInterval(() => {
      const current = held.current;
      if (!current || key !== current.key) return;
      const seconds = Math.ceil((current.end - Date.now()) / 1000);
      if (seconds <= 0) release();
      else setRemaining(seconds);
    }, 250);
    return () => clearInterval(timer);
  }, [key, active]);
  function approve(callback: () => void) {
    if (!key) {
      callback();
      return;
    }
    if (held.current) return;
    held.current = { key, approve: callback, end: Date.now() + 30000 };
    setRemaining(30);
  }
  return { required, approve, release, cancel, remaining };
}
