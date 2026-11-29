import { act, render, screen, fireEvent } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useDashboardPushToast } from "./useDashboardPushToast";

const effects = vi.hoisted(() => ({
  navigate: vi.fn(),
  refresh: vi.fn(),
  invalidateHistory: vi.fn(),
  emitSessionEvent: vi.fn(),
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: { count?: number }) =>
      values?.count ? `${key}:${values.count}` : key,
  }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => effects.navigate }));
vi.mock("../api/request", () => ({
  getAuthToken: () => "synthetic-test-session",
}));
vi.mock("../api/modules/wsNotifications", () => ({
  buildDashboardNotifyWsUrl: () => "ws://localhost/notifications",
}));
vi.mock("../context/AgentContext", () => ({
  useAgent: () => ({ agents: [], refresh: effects.refresh }),
}));
vi.mock("../pages/Experts/components/iconForName", () => ({
  ExpertIcon: () => null,
}));
vi.mock("../pages/Chat/hooks/chatStore", () => ({
  invalidateHistory: effects.invalidateHistory,
  emitSessionEvent: effects.emitSessionEvent,
}));

class TestSocket {
  static OPEN = 1;
  static instances: TestSocket[] = [];
  readyState = 1;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  send = vi.fn();
  close = vi.fn();
  constructor() {
    TestSocket.instances.push(this);
  }
  emit(value: unknown) {
    this.onmessage?.({ data: JSON.stringify(value) });
  }
}

beforeEach(() => {
  vi.clearAllMocks();
  TestSocket.instances = [];
  vi.stubGlobal("WebSocket", TestSocket);
});
afterEach(() => vi.unstubAllGlobals());

function Shelf() {
  return useDashboardPushToast();
}
function push(text = "A concrete result", thread = "original") {
  act(() =>
    TestSocket.instances[0].emit({
      type: "dashboard_push",
      agent_id: "host",
      agent_name: "Expert A",
      thread_id: thread,
      text,
    }),
  );
}

describe("collapsed expert notification delivery", () => {
  it("refreshes original history without showing a quiet-success notice", () => {
    render(<Shelf />);
    act(() =>
      TestSocket.instances[0].emit({
        type: "dashboard_push",
        agent_id: "host",
        thread_id: "original",
        text: "Worker finished",
        toast: false,
        notify: false,
      }),
    );
    expect(effects.refresh).toHaveBeenCalledWith({ silent: true });
    expect(effects.invalidateHistory).toHaveBeenCalledWith("original");
    expect(effects.emitSessionEvent).toHaveBeenCalledWith({
      kind: "sessionsChanged",
      sessionId: "original",
      agentId: "host",
    });
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("collects visible pushes without auto-expanding or stacking toasts", () => {
    render(<Shelf />);
    push();
    const trigger = screen.getByRole("button", {
      name: "chat.pushToast.unread:1",
    });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("A concrete result")).toBeNull();
    fireEvent.mouseEnter(trigger.parentElement!);
    expect(screen.getByText("A concrete result")).toBeVisible();
    fireEvent.mouseLeave(trigger.parentElement!);
    expect(trigger).toHaveAttribute("aria-expanded", "false");
  });

  it("groups messages by conversation, retains the count and opens the correct thread", () => {
    render(<Shelf />);
    push("First");
    push("Latest");
    const trigger = screen.getByRole("button", {
      name: "chat.pushToast.unread:2",
    });
    fireEvent.click(trigger);
    expect(screen.queryByText("First")).toBeNull();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: /Expert A.*Latest/ }));
    expect(effects.navigate).toHaveBeenCalledExactlyOnceWith(
      "/chat/host/original",
    );
    expect(screen.queryByRole("listitem")).toBeNull();
    push("Next round");
    expect(
      screen.getByRole("button", { name: "chat.pushToast.unread:1" }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("supports focus, Escape and outside dismissal without discarding notices", () => {
    render(<Shelf />);
    push();
    const trigger = screen.getByRole("button", {
      name: "chat.pushToast.unread:1",
    });
    act(() => trigger.focus());
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    fireEvent.keyDown(trigger, { key: "Escape" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(trigger);
    fireEvent.pointerDown(document.body);
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(effects.navigate).not.toHaveBeenCalled();
  });

  it("clears notices without navigating and keeps the next push collapsed", () => {
    render(<Shelf />);
    push();
    push("Other task", "other");
    fireEvent.click(
      screen.getByRole("button", { name: "chat.pushToast.unread:2" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "chat.pushToast.clear" }),
    );
    expect(effects.navigate).not.toHaveBeenCalled();
    push("Another result");
    expect(
      screen.getByRole("button", { name: "chat.pushToast.unread:1" }),
    ).toHaveAttribute("aria-expanded", "false");
  });
});
