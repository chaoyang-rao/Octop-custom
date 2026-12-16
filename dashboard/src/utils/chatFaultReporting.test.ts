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
