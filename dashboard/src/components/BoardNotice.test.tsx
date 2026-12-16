import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { boardMonitorsApi } from "../api/modules/boardMonitors";
import type { MonitorEvent } from "../api/types/boardMonitors";
import { CurrentUserProvider } from "../hooks/useCurrentUser";
import { useDashboardPushToast } from "../hooks/useDashboardPushToast";
import BoardNotice from "./BoardNotice";

vi.mock("../api/modules/boardMonitors", () => ({
  boardMonitorsApi: { inbox: vi.fn() },
}));
vi.mock("../api/modules/wsNotifications", () => ({
  buildDashboardNotifyWsUrl: () => "ws://localhost/notifications",
}));
vi.mock("../api/request", () => ({ getAuthToken: () => "test" }));
vi.mock("../context/AgentContext", () => ({
  useAgent: () => ({ refresh: vi.fn(), agents: [] }),
}));
vi.mock("../pages/Chat/hooks/chatStore", () => ({
  emitSessionEvent: vi.fn(),
  invalidateHistory: vi.fn(),
}));
vi.mock("./DashboardPushShelf", () => ({ default: () => null }));

const inbox = vi.mocked(boardMonitorsApi.inbox);
const event: MonitorEvent = {
  id: "first",
  kind: "alert",
  message: "First alert",
  channel: "app",
  read: false,
  at: "2026-12-15T07:00:00Z",
};
const update = async () =>
  act(async () => {
    window.dispatchEvent(new Event("octop:board-notice"));
  });

afterEach(() => {
  vi.unstubAllGlobals();
  inbox.mockReset();
});

function Route() {
  const location = useLocation();
  return (
    <output>
      {location.pathname}
      {location.state?.monitorEvents ? " events" : ""}
    </output>
  );
}
function Frame({
  user = 1,
  allowed = true,
}: {
  user?: number;
  allowed?: boolean;
}) {
  return (
    <MemoryRouter>
      <App>
        <CurrentUserProvider
          user={{
            id: user,
            username: "user-" + user,
            role: "user",
            locale: "zh",
            display_name: null,
            permissions: allowed ? ["connector_enabled"] : [],
          }}
          setUser={vi.fn()}
        >
          <BoardNotice />
          <Route />
        </CurrentUserProvider>
      </App>
    </MemoryRouter>
  );
}

it("refreshes the inbox when a socket opens or signals an alert and ignores other frames", () => {
  class Socket {
    static instance: Socket;
    constructor() {
      Socket.instance = this;
    }
    onopen?: () => void;
    onmessage?: (message: { data: string }) => void;
    close = vi.fn();
  }
  vi.stubGlobal("WebSocket", Socket);
  function Shelf() {
    return useDashboardPushToast();
  }
  const listener = vi.fn();
  window.addEventListener("octop:board-notice", listener);
  try {
    const { unmount } = render(
      <MemoryRouter>
        <Shelf />
      </MemoryRouter>,
    );
    const socket = Socket.instance;
    socket.onopen?.();
    socket.onmessage?.({ data: '{"type":"pong"}' });
    socket.onmessage?.({ data: '{"type":"board_notice"}' });
    expect(listener).toHaveBeenCalledTimes(2);
    unmount();
    socket.onmessage?.({ data: '{"type":"board_notice"}' });
    expect(listener).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener("octop:board-notice", listener);
  }
});

it("keeps a single dismissible notice and opens the monitor events route", async () => {
  inbox.mockResolvedValue({ count: 2, latest: event });
  render(<Frame />);
  await screen.findByText(event.message);
  await update();
  expect(screen.getAllByRole("alert")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "common.view" }));
  expect(screen.getByText("/boards events")).toBeVisible();
  await waitFor(() => expect(screen.queryByText(event.message)).toBeNull());
  await update();
  expect(screen.queryByText(event.message)).toBeNull();
  inbox.mockResolvedValue({
    count: 3,
    latest: {
      ...event,
      id: "second",
      kind: "recovery",
      message: "Back to normal",
    },
  });
  await update();
  expect(await screen.findByText("Back to normal")).toBeVisible();
  inbox.mockResolvedValue({ count: 0, latest: null });
  await update();
  await waitFor(() => expect(screen.queryByText("Back to normal")).toBeNull());
});

it("ignores late responses across accounts and clears the notice when permission is lost", async () => {
  let resolve!: (value: { count: number; latest: MonitorEvent }) => void;
  inbox
    .mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    )
    .mockResolvedValue({
      count: 1,
      latest: { ...event, message: "Second account" },
    });
  const { rerender } = render(<Frame allowed={false} />);
  await update();
  expect(inbox).not.toHaveBeenCalled();
  rerender(<Frame />);
  rerender(<Frame user={2} />);
  await screen.findByText("Second account");
  await act(async () => resolve({ count: 1, latest: event }));
  expect(screen.queryByText(event.message)).toBeNull();
  rerender(<Frame user={2} allowed={false} />);
  await waitFor(() => expect(screen.queryByText("Second account")).toBeNull());
  await update();
  expect(inbox).toHaveBeenCalledTimes(2);
});
