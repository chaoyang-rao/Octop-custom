import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ToolsTabs from "./ToolsTabs";

const state = vi.hoisted(() => ({
  user: { role: "user", permissions: ["tools"] },
  agents: [{ agent_id: "mine", is_owner: true, bridge: false }],
}));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => state.user,
}));
vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ agents: state.agents }),
}));
vi.mock("./ToolsPanel", () => ({ default: () => null }));
vi.mock("../ACP", () => ({ ACPPanel: () => null }));
vi.mock("../../../components/TabLabel/TabBar", () => ({
  default: ({ tabs }: { tabs: { key: string }[] }) => (
    <div>
      {tabs.map((tab) => (
        <span key={tab.key}>{tab.key}</span>
      ))}
    </div>
  ),
}));

afterEach(cleanup);
describe("owned expert ACP entry", () => {
  it.each([
    ["mine", true, false, ["tools"], true],
    ["mine", false, false, ["tools"], false],
    ["bridge:link:peer", true, true, ["tools"], false],
    ["mine", true, false, [], false],
  ])(
    "checks ownership, permission and local scope: %s %s %s %s",
    (id, owner, bridge, permissions, visible) => {
      state.user = { role: "user", permissions };
      state.agents = [{ agent_id: id, is_owner: owner, bridge }];
      render(<ToolsTabs agentId={id} />);
      expect(Boolean(screen.queryByText("acp"))).toBe(visible);
    },
  );
  it("keeps the administrator entry", () => {
    state.user = { role: "admin", permissions: [] };
    render(<ToolsTabs agentId={null} />);
    expect(screen.getByText("acp")).toBeTruthy();
  });
});
