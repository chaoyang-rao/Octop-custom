import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ScopedMemoryPanel from "./ScopedMemoryPanel";
import type { ScopedMemoryList } from "../../../api/modules/scopedMemory";

const api = vi.hoisted(() => ({
  list: vi.fn(),
  save: vi.fn(),
  retire: vi.fn(),
  revisions: vi.fn(),
}));
vi.mock("../../../api/modules/scopedMemory", () => ({ scopedMemoryApi: api }));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

const result = (assertion = "Confirmed project rule"): ScopedMemoryList => ({
  scope: "project",
  scope_token: "project-scope-token",
  default_scope: "project",
  available_scopes: ["user", "project", "expert", "session"],
  project_name: "Project A",
  items: [
    {
      id: "atom-original",
      assertion,
      created_at: "2026-11-04T01:00:00Z",
      sources: [
        {
          thread_id: "source-thread",
          agent_id: "source-expert",
          title: "Source discussion",
          created_at: "2026-11-04T01:00:00Z",
          origin: "user",
        },
      ],
    },
  ],
  total: 1,
  has_more: false,
});
const wrap = (agentId = "expert-a", threadId = "actual-thread") => (
  <MemoryRouter>
    <ScopedMemoryPanel
      agentId={agentId}
      threadId={threadId}
      onClose={vi.fn()}
    />
  </MemoryRouter>
);

describe("ScopedMemoryPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.list.mockResolvedValue(result());
    api.save.mockResolvedValue({ atom_id: "atom-new" });
  });

  it("links the real source conversation and corrects in the resolved project scope", async () => {
    render(wrap());
    expect(
      await screen.findByText("Confirmed project rule"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Source discussion/ }),
    ).toHaveAttribute("href", "/chat/source-expert/source-thread");
    fireEvent.click(
      screen.getByRole("button", { name: "scopedMemory.correct" }),
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "scopedMemory.content" }),
      { target: { value: "Corrected project rule" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "common.save" }));
    await waitFor(() =>
      expect(api.save).toHaveBeenCalledWith(
        "expert-a",
        "actual-thread",
        "project",
        "Corrected project rule",
        "project-scope-token",
        "atom-original",
      ),
    );
  });

  it("discards a late response from a different expert and thread", async () => {
    let finish!: (value: ScopedMemoryList) => void;
    api.list.mockImplementationOnce(
      () =>
        new Promise<ScopedMemoryList>((resolve) => {
          finish = resolve;
        }),
    );
    const view = render(wrap("expert-a", "old-thread"));
    await waitFor(() => expect(api.list).toHaveBeenCalled());
    view.rerender(wrap("expert-b", "new-thread"));
    expect(
      await screen.findByText("Confirmed project rule"),
    ).toBeInTheDocument();
    await act(async () => {
      finish(result("Private old project fact"));
    });
    expect(
      screen.queryByText("Private old project fact"),
    ).not.toBeInTheDocument();
    expect(api.list).toHaveBeenLastCalledWith(
      "expert-b",
      "new-thread",
      "auto",
      "",
      0,
      false,
    );
  });

  it("prevents saving when the server cannot authorize the scope", async () => {
    api.list.mockRejectedValue(new Error("Memory unavailable"));
    render(wrap());
    expect(await screen.findByText("Memory unavailable")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "common.save" })).toBeDisabled();
    expect(api.save).not.toHaveBeenCalled();
  });

  it("supports group and team scopes for Feishu AI colleague threads", async () => {
    api.list.mockResolvedValue({
      ...result("Shared group decision"),
      scope: "group",
      scope_token: "group-scope-token",
      default_scope: "group",
      available_scopes: ["session", "group", "team"],
      project_name: null,
    });
    render(wrap("expert-a", "feishu-group-thread"));
    expect(
      await screen.findByText("Shared group decision"),
    ).toBeInTheDocument();
    fireEvent.change(
      screen.getByRole("textbox", { name: "scopedMemory.content" }),
      { target: { value: "Weekly sync is on Monday" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "common.save" }));
    await waitFor(() =>
      expect(api.save).toHaveBeenCalledWith(
        "expert-a",
        "feishu-group-thread",
        "group",
        "Weekly sync is on Monday",
        "group-scope-token",
        undefined,
      ),
    );
  });

  it("renders G10 fact_type, last_verified_at, and staleness_status columns", async () => {
    api.list.mockResolvedValue({
      ...result(),
      items: [
        {
          id: "atom-stale",
          assertion: "East warehouse KPI target is 0.8%",
          created_at: "2026-12-10T01:00:00Z",
          fact_type: "in_progress",
          last_verified_at: "2026-12-12T01:00:00Z",
          staleness_status: "needs_verification",
          sources: [],
        },
        {
          id: "atom-expired",
          assertion: "Yesterday closing count was 112",
          created_at: "2026-12-26T01:00:00Z",
          fact_type: "business_snapshot",
          last_verified_at: "2026-12-26T01:00:00Z",
          staleness_status: "expired",
          sources: [],
        },
      ],
      total: 2,
    });
    render(wrap());
    expect(
      await screen.findByText("East warehouse KPI target is 0.8%"),
    ).toBeInTheDocument();
    expect(screen.getAllByText("事实类型")).toHaveLength(2);
    expect(screen.getAllByText("最后核验日")).toHaveLength(2);
    expect(screen.getAllByText("过期状态")).toHaveLength(2);
    expect(screen.getByText("进行中事项")).toBeInTheDocument();
    expect(screen.getByText("业务快照")).toBeInTheDocument();
    expect(screen.getByText("待核实")).toBeInTheDocument();
    expect(screen.getByText("已过期")).toBeInTheDocument();
  });
});
