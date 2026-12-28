import { describe, expect, it, vi } from "vitest";
import { request } from "../request";
import { proactiveOnboardingApi as api } from "./proactiveOnboarding";

vi.mock("../request", () => ({ request: vi.fn() }));

describe("proactive onboarding HTTP contract", () => {
  it("uses the phase-one routes for the complete desktop flow", () => {
    const controller = new AbortController();
    const signal = controller.signal;
    const credentials = {
      app_id: "cli_0123456789abcdef",
      app_secret: "test-only",
    };
    api.status(signal);
    api.refresh(signal);
    api.snooze(signal);
    api.dismiss(signal);
    api.pause(signal);
    api.resume(signal);
    api.bind(credentials, signal);
    api.migrateCloud(credentials, signal);
    api.oauthStart(signal);
    api.oauthStatus("opaque/id", signal);
    api.resumeWelcome(signal);
    const root = "/briefs/proactive/onboarding";
    expect(vi.mocked(request).mock.calls).toEqual([
      [root, { cache: "no-store", signal }],
      [root, { cache: "no-store", signal }],
      ...["snooze", "dismiss", "pause", "resume"].map((mode) => [
        root + "/reminder",
        { method: "POST", signal, body: JSON.stringify({ mode }) },
      ]),
      [
        root + "/bind",
        { method: "POST", signal, body: JSON.stringify(credentials) },
      ],
      [
        root + "/bind",
        { method: "POST", signal, body: JSON.stringify(credentials) },
      ],
      [root + "/oauth/start", { method: "POST", signal }],
      [root + "/oauth/status/opaque%2Fid", { cache: "no-store", signal }],
      [root + "/welcome", { method: "POST", signal }],
    ]);
  });
});
