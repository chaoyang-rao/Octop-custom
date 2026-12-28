import { describe, expect, it, vi } from "vitest";
import { request } from "../request";
import { proactiveOnboardingApi as api } from "./proactiveOnboarding";

vi.mock("../request", () => ({ request: vi.fn() }));

describe("proactive onboarding HTTP contract", () => {
  it.each(["cloud", "local"] as const)(
    "uses the shared routes for %s",
    (mode) => {
      vi.mocked(request).mockClear();
      const controller = new AbortController();
      const signal = controller.signal;
      const headers = { "X-Octop-Onboarding-Mode": mode };
      const post = { method: "POST", signal, headers };
      const credentials = {
        app_id: "cli_0123456789abcdef",
        app_secret: "test-only",
      };
      api.status(signal);
      api.refresh(signal);
      api.snooze(mode, signal);
      api.dismiss(mode, signal);
      api.pause(mode, signal);
      api.resume(mode, signal);
      api.bind(credentials, mode, signal);
      api.migrateCloud(credentials, mode, signal);
      api.oauthStart(mode, signal);
      api.oauthStatus("opaque/id", mode, signal);
      api.resumeWelcome(mode, signal);
      const root = "/briefs/proactive/onboarding";
      expect(vi.mocked(request).mock.calls).toEqual([
        [root, { cache: "no-store", signal }],
        [root, { cache: "no-store", signal }],
        ...["snooze", "dismiss", "pause", "resume"].map((mode) => [
          root + "/reminder",
          { ...post, body: JSON.stringify({ mode }) },
        ]),
        [root + "/bind", { ...post, body: JSON.stringify(credentials) }],
        [root + "/bind", { ...post, body: JSON.stringify(credentials) }],
        [root + "/oauth/start", post],
        [
          root + "/oauth/status/opaque%2Fid",
          { cache: "no-store", signal, headers },
        ],
        [root + "/welcome", post],
      ]);
    },
  );
});
