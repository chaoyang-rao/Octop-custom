import { beforeEach, describe, expect, it, vi } from "vitest";
import { acpApi } from "./acp";
import { request } from "../request";

vi.mock("../request", () => ({ request: vi.fn() }));

describe("ACP runner scope", () => {
  beforeEach(() => vi.clearAllMocks());

  it("uses owned-agent routes without changing the delegation toggle", async () => {
    await acpApi.getGlobalRunners("mine");
    expect(request).toHaveBeenLastCalledWith(
      "/agents/mine/acp-runners",
      expect.anything(),
    );
    await acpApi.updateGlobalRunners({}, "mine");
    expect(request).toHaveBeenLastCalledWith("/agents/mine/acp-runners", {
      method: "PUT",
      body: JSON.stringify({ runners: {} }),
      headers: { "X-Octop-Agent-Id": "mine" },
    });
  });

  it("retains admin global routes and remote bridge forwarding", async () => {
    await acpApi.getGlobalRunners();
    expect(request).toHaveBeenLastCalledWith("/acp", { headers: undefined });
    await acpApi.updateGlobalRunners({}, "bridge:connection:remote");
    expect(request).toHaveBeenLastCalledWith("/acp", {
      method: "PUT",
      body: JSON.stringify({ runners: {} }),
      headers: { "X-Octop-Agent-Id": "bridge:connection:remote" },
    });
  });
});
