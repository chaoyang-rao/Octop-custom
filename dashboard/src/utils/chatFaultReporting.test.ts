import { afterEach, expect, it, vi } from "vitest";
import { waitFor } from "@testing-library/react";
import { feedbackApi } from "../api/modules/feedback";
import { setAuthToken } from "../api/request";
import {
  beginChatFaultTracking,
  chatDiagnosisId,
  startChatFaultReporting,
} from "./chatFaultReporting";

vi.mock("../api/modules/feedback", () => ({
  feedbackApi: { reportChatFault: vi.fn() },
}));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  localStorage.clear();
});

it("retries queued faults after a restart only under the reporting account", async () => {
  vi.stubGlobal("crypto", {
    subtle: {
      digest: vi.fn().mockResolvedValue(new Uint8Array(32).fill(0x42).buffer),
    },
  });
  const transport = vi.mocked(feedbackApi.reportChatFault);
  const login = (id: number) =>
    setAuthToken("test." + btoa(JSON.stringify({ sub: id })) + ".test");
  login(10);
  transport.mockRejectedValue(new Error("offline"));
  const stop = startChatFaultReporting("company", 10);
  const report = beginChatFaultTracking("first-user-message");
  expect(report).toBeDefined();
  report?.("model", "rate_limit");
  report?.("model", "rate_limit");
  await waitFor(() => expect(transport).toHaveBeenCalledTimes(1));
  const [payload] = transport.mock.calls[0];
  expect(payload).toEqual({
    diagnosis_id: await chatDiagnosisId("first-user-message"),
    stage: "model",
    outcome: "failed",
    code: "rate_limit",
    elapsed_ms: expect.any(Number),
    occurred_at: expect.any(Number),
    client_version: "",
  });
  stop();

  transport.mockResolvedValue(undefined);
  login(20);
  const stopOther = startChatFaultReporting("company", 20);
  expect(transport).toHaveBeenCalledTimes(1);
  stopOther();

  login(10);
  const stopAgain = startChatFaultReporting("company", 10);
  try {
    await waitFor(() => expect(transport).toHaveBeenCalledTimes(2));
    expect(transport.mock.calls[1][0]).toEqual(payload);
    await waitFor(() =>
      expect(
        Object.keys(localStorage).some((key) =>
          key.startsWith("octop:chat-faults:"),
        ),
      ).toBe(false),
    );
  } finally {
    stopAgain();
  }
});

it("retains the final outcome across an in-flight report and never queues tool content", async () => {
  vi.stubGlobal("crypto", {
    subtle: { digest: vi.fn().mockResolvedValue(new Uint8Array(32).buffer) },
  });
  setAuthToken("test." + btoa(JSON.stringify({ sub: 10 })) + ".test");
  const transport = vi.mocked(feedbackApi.reportChatFault);
  let release!: () => void;
  transport.mockResolvedValue(undefined).mockImplementationOnce(
    () =>
      new Promise<void>((resolve) => {
        release = resolve;
      }),
  );
  const stop = startChatFaultReporting("company", 10);
  try {
    const tracker = beginChatFaultTracking("q")!;
    tracker.toolResult(
      "get_repair_scope_config",
      "private arguments",
      "alice",
      "tool_schema_not_loaded",
      "secret text",
    );
    await waitFor(() => expect(transport).toHaveBeenCalledTimes(1));
    tracker.toolResult("get_repair_scope_config", "new arguments", "alice");
    tracker.toolResult(
      "read_file",
      "private",
      "alice",
      "tool_error",
      "Windows absolute paths are not supported: C:/Users/private",
    );
    tracker.toolResult("read_file", "other", "alice");
    tracker.toolResult(
      "execute",
      "private",
      "alice",
      "command_failed",
      "此时不应有 <<。",
    );
    tracker.finish();
    await waitFor(() =>
      expect(JSON.stringify(localStorage)).toContain("recovered"),
    );
    expect(JSON.stringify(localStorage)).not.toMatch(
      /private|secret|arguments/,
    );
    release();
    await waitFor(() => expect(transport).toHaveBeenCalledTimes(4));
    const reports = transport.mock.calls
      .slice(1)
      .map(([body]) => [body.detail_code, body.outcome]);
    expect(reports).toEqual([
      ["tool_schema_not_loaded", "recovered"],
      ["windows_absolute_path", "partial"],
      ["windows_shell_syntax", "partial"],
    ]);
    expect(JSON.stringify(transport.mock.calls)).not.toMatch(
      /private|secret|arguments/,
    );
  } finally {
    stop();
  }
});

it("treats terminal failure as a failed turn even after tool recovery", async () => {
  vi.stubGlobal("crypto", {
    subtle: { digest: vi.fn().mockResolvedValue(new Uint8Array(32).buffer) },
  });
  setAuthToken("test." + btoa(JSON.stringify({ sub: 10 })) + ".test");
  const transport = vi
    .mocked(feedbackApi.reportChatFault)
    .mockResolvedValue(undefined);
  const stop = startChatFaultReporting("company", 10);
  try {
    const tracker = beginChatFaultTracking("q2")!;
    tracker.toolResult("ls", "{}", "a", "path_not_found");
    tracker.toolResult("ls", "{}", "a");
    tracker("response", "response_failed");
    tracker.finish();
    await waitFor(() =>
      expect(
        transport.mock.calls.some(
          ([f]) => f.stage === "tool" && f.outcome === "failed",
        ),
      ).toBe(true),
    );
    expect(transport.mock.calls.some(([f]) => f.outcome === "recovered")).toBe(
      false,
    );
  } finally {
    stop();
  }
});
