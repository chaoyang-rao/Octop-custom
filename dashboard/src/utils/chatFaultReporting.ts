import {
  feedbackApi,
  type ChatFault,
  type FaultCode,
  type FaultStage,
} from "../api/modules/feedback";
import { readStoredUpdateStatus } from "./updateStatusCache";
import { getAuthToken } from "../api/request";
import { parseApiError } from "./apiError";

const OUTBOX_LIMIT = 100;
const MAX_AGE_SECONDS = 7 * 24 * 60 * 60;
const RETRY_MS = 60_000;

interface Reporter {
  key: string;
  userId: number;
  controller: AbortController;
  pending: Map<string, ChatFault>;
  sending: boolean;
}

let reporter: Reporter | undefined;

export async function chatDiagnosisId(
  messageId: string,
): Promise<string | undefined> {
  // Only a digest of the durable user message ID goes to the center.
  if (!messageId || !globalThis.crypto?.subtle) return undefined;
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(messageId),
  );
  return (
    "D-" +
    Array.from(new Uint8Array(digest).slice(0, 16), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("")
  );
}

function readQueue(prefix: string): Map<string, ChatFault> {
  const queue = new Map<string, ChatFault>();
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(prefix)) continue;
      const stored = localStorage.getItem(key);
      if (stored) queue.set(key, JSON.parse(stored) as ChatFault);
    }
  } catch {
    // This session can still deliver when storage is unavailable.
  }
  return queue;
}

function matchesCurrentUser(userId: number): boolean {
  try {
    const payload = getAuthToken()
      .split(".")[1]
      ?.replace(/-/g, "+")
      .replace(/_/g, "/");
    return Boolean(payload && Number(JSON.parse(atob(payload)).sub) === userId);
  } catch {
    return false;
  }
}

function discard(active: Reporter, key: string): void {
  active.pending.delete(key);
  try {
    localStorage.removeItem(key);
  } catch {
    // The center also deduplicates a replay from another window.
  }
}

async function flush(active: Reporter): Promise<void> {
  if (active.sending || active.controller.signal.aborted) return;
  active.sending = true;
  try {
    const earliest = Date.now() / 1000 - MAX_AGE_SECONDS;
    for (const [key, fault] of active.pending) {
      if (fault.occurred_at < earliest) {
        discard(active, key);
        continue;
      }
      if (
        active.controller.signal.aborted ||
        !matchesCurrentUser(active.userId)
      )
        break;
      const request = new AbortController();
      const abort = () => request.abort();
      active.controller.signal.addEventListener("abort", abort, { once: true });
      const timeout = window.setTimeout(abort, 25_000);
      try {
        await feedbackApi.reportChatFault(fault, request.signal);
      } catch (failure) {
        // Retry with the original ID when the company center is reachable.
        if (parseApiError(failure)?.code !== "FEEDBACK_INVALID") break;
      } finally {
        window.clearTimeout(timeout);
        active.controller.signal.removeEventListener("abort", abort);
      }
      discard(active, key);
    }
  } finally {
    active.sending = false;
  }
}

export function startChatFaultReporting(
  scope: string,
  userId: number,
): () => void {
  const key = `octop:chat-faults:${scope}:${userId}:`;
  const active: Reporter = {
    key,
    userId,
    controller: new AbortController(),
    pending: readQueue(key),
    sending: false,
  };
  reporter = active;
  const retry = () => void flush(active);
  retry();
  window.addEventListener("online", retry);
  const interval = window.setInterval(retry, RETRY_MS);
  return () => {
    if (reporter === active) reporter = undefined;
    active.controller.abort();
    window.removeEventListener("online", retry);
    window.clearInterval(interval);
  };
}

export function beginChatFaultTracking(messageId: string | null | undefined) {
  const active = reporter;
  if (!active || !messageId) return undefined;
  const started = Date.now();
  const diagnosis = chatDiagnosisId(messageId).catch(() => undefined);
  const version = readStoredUpdateStatus();
  const rawVersion = version?.custom_version ?? version?.current_version ?? "";
  const clientVersion =
    /^(?:[0-9]+(?:\.[0-9]+){0,3}(?:(?:a|b|rc|\.post|\.dev)[0-9]+){0,2})$/.test(
      rawVersion,
    )
      ? rawVersion.slice(0, 80)
      : "";
  const seen = new Set<string>();
  return (stage: FaultStage, code: FaultCode) => {
    const key = `${stage}:${code}`;
    if (seen.has(key)) return;
    seen.add(key);
    const now = Date.now();
    void diagnosis.then((id) => {
      if (!id || reporter !== active) return;
      const fault = {
        diagnosis_id: id,
        stage,
        code,
        occurred_at: Math.floor(now / 1000),
        elapsed_ms: Math.max(0, Math.min(86_400_000, now - started)),
        client_version: clientVersion,
      };
      const storageKey = active.key + id + ":" + key;
      active.pending.set(storageKey, fault);
      try {
        localStorage.setItem(storageKey, JSON.stringify(fault));
      } catch {
        // Keep this failure in memory for the current session.
      }
      const queued = [...active.pending].sort(
        (a, b) => b[1].occurred_at - a[1].occurred_at,
      );
      for (const [staleKey] of queued.slice(OUTBOX_LIMIT))
        discard(active, staleKey);
      void flush(active);
    });
  };
}

export function classifyChatFault(
  raw: string | undefined,
  fallback: FaultCode,
): FaultCode {
  switch (raw?.toLowerCase()) {
    case "rate_limit":
    case "dora_model_rate_limited":
    case "429":
      return "rate_limit";
    case "forbidden":
    case "permission_denied":
    case "enterprise_access_denied":
    case "403":
      return "permission_denied";
    case "auth_failed":
    case "auth":
    case "401":
      return "authentication";
    case "timeout":
    case "timeout_network":
    case "stream_stall":
    case "408":
    case "504":
      return "timeout";
    case "insufficient_balance":
    case "402":
      return "insufficient_balance";
    case "context_length":
      return "context_length";
    case "provider_unavailable":
    case "dora_model_unavailable":
    case "500":
    case "502":
    case "503":
      return "provider_unavailable";
    default:
      return fallback;
  }
}
