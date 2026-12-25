import {
  feedbackApi,
  type ChatFault,
  type FaultCode,
  type FaultStage,
  type FaultDetail,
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
      // A terminal update may have replaced the in-flight provisional report.
      if (active.pending.get(key) === fault) discard(active, key);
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
  if (!reporter || !messageId) return undefined;
  const active = reporter;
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
  type Event = Omit<ChatFault, "diagnosis_id">;
  const faults = new Map<string, Event>();
  // Retry matching is local to this turn. Never persist arguments or output.
  const unmatched = new Map<string, Set<string>>();
  let terminalFailure = false;
  function queue(key: string, event: Event) {
    void diagnosis.then((id) => {
      if (!id || reporter !== active) return;
      const fault = { ...event, diagnosis_id: id };
      const storageKey = active.key + id + ":" + key;
      active.pending.delete(storageKey);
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
  }

  function report(
    stage: FaultStage,
    code: FaultCode,
    toolName = "",
    detail: FaultDetail = "",
  ) {
    const key = [stage, code, toolName, detail].join(":");
    if (stage !== "tool") terminalFailure = true;
    if (faults.has(key)) return key;
    const now = Date.now();
    const event: Event = {
      stage,
      code,
      occurred_at: Math.floor(now / 1000),
      elapsed_ms: Math.max(0, Math.min(86_400_000, now - started)),
      client_version: clientVersion,
      ...(stage === "tool"
        ? { tool_name: toolName, detail_code: detail }
        : { outcome: "failed" as const }),
    };
    faults.set(key, event);
    queue(key, event);
    if (terminalFailure) finish();
    return key;
  }

  function toolResult(
    name: string,
    args: string,
    speaker: string,
    errorCode?: string,
    output = "",
  ) {
    const tool = /^[A-Za-z_][A-Za-z0-9_.-]{0,127}$/.test(name) ? name : "";
    const identity = JSON.stringify([speaker, name]);
    const signature = JSON.stringify([speaker, name, args]);
    if (errorCode) {
      const detail = toolDetail(errorCode, output);
      const key = report(
        "tool",
        classifyChatFault(errorCode, "tool_failed"),
        tool,
        detail,
      );
      const pending = unmatched.get(key) ?? new Set<string>();
      pending.add(detail === "tool_schema_not_loaded" ? identity : signature);
      unmatched.set(key, pending);
    } else if (tool) {
      for (const pending of unmatched.values()) {
        pending.delete(identity);
        pending.delete(signature);
      }
    }
  }

  function finish() {
    for (const [key, event] of faults) {
      if (event.stage !== "tool") continue;
      const outcome = terminalFailure
        ? "failed"
        : unmatched.get(key)?.size
        ? "partial"
        : "recovered";
      if (event.outcome === outcome) continue;
      const updated: Event = { ...event, outcome };
      faults.set(key, updated);
      queue(key, updated);
    }
  }
  return Object.assign(report, { toolResult, finish });
}

function toolDetail(code: string, output: string): FaultDetail {
  switch (code.toLowerCase()) {
    case "tool_schema_not_loaded":
    case "tool_not_authorized":
    case "path_not_found":
    case "invalid_arguments":
      return code.toLowerCase() as FaultDetail;
    case "permission_denied":
    case "forbidden":
    case "403":
      return "access_denied";
    case "timeout":
    case "timeout_network":
    case "tool_timeout":
      return "tool_timeout";
  }
  if (/Windows absolute paths are not supported/i.test(output))
    return "windows_absolute_path";
  if (
    /此时不应有|was unexpected at this time|Windows requires a standalone Python/i.test(
      output,
    )
  )
    return "windows_shell_syntax";
  if (/path_not_found|no such file or directory|找不到文件/i.test(output))
    return "path_not_found";
  return code === "command_failed" ? "command_failed" : "tool_error";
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
