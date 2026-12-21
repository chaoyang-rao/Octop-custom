import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import ClientUpdateNotice from "./ClientUpdateNotice";
import {
  clientUpdatesApi,
  installNativeClientUpdate,
  type ClientUpdateStatus,
} from "../../api/modules/clientUpdates";

const queueState = vi.hoisted(() => ({ queued: false, userId: 1 }));
vi.mock("../Chat/hooks/useChatMessageQueue", () => ({
  hasQueuedChatMessages: () => queueState.queued,
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: queueState.userId }),
}));
vi.mock("../../utils/desktopChrome", () => ({ isDesktopShell: () => true }));
vi.mock("../../api/modules/clientUpdates", () => ({
  clientUpdatesApi: {
    status: vi.fn(),
    check: vi.fn(),
    download: vi.fn(),
    prepare: vi.fn(),
    abort: vi.fn(),
    cancel: vi.fn(),
  },
  installNativeClientUpdate: vi.fn(),
}));
const state: ClientUpdateStatus = {
  supported: true,
  platform: "darwin-arm64",
  current_version: "1.0.3b3.post2026111703",
  revision: 1,
  available: true,
  version: "1.0.3b3.post2026111801",
  notes: "Company release",
  busy: false,
  job: null,
  error_code: null,
  last_check: 1,
};
const job = {
  id: "a".repeat(32),
  phase: "downloaded" as const,
  downloaded_bytes: 4,
  total_bytes: 4,
  target_version: state.version!,
  error_code: null,
};
beforeEach(() => {
  vi.clearAllMocks();
  queueState.userId = 1;
  localStorage.removeItem("octop:idle-install:1");
  localStorage.removeItem("octop:idle-install:2");
  queueState.queued = false;
  vi.mocked(clientUpdatesApi.status).mockResolvedValue(state);
  vi.mocked(clientUpdatesApi.check).mockResolvedValue(state);
});

it("retains idle-install consent while a new download replaces an accepted old job", async () => {
  const old = {
    ...state,
    job: {
      ...job,
      phase: "accepted" as const,
      target_version: state.current_version!,
    },
  };
  let current: ClientUpdateStatus = old;
  vi.mocked(clientUpdatesApi.status).mockImplementation(async () => ({
    ...current,
  }));
  let finish!: (value: ClientUpdateStatus) => void;
  vi.mocked(clientUpdatesApi.download).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: job.id });
  vi.mocked(installNativeClientUpdate).mockResolvedValue();
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  await act(async () => {
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.upgradeIdle" }),
    );
    await Promise.resolve();
  });
  expect(screen.queryByText("clientUpdates.scheduledIdle")).toBeInTheDocument();
  await act(async () => {
    current = { ...state, job };
    finish(current);
  });
  await waitFor(() =>
    expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id),
  );
});

it("ignores an old check that finishes after the new download job was created", async () => {
  const old = {
    ...state,
    job: {
      ...job,
      phase: "accepted" as const,
      target_version: state.current_version!,
    },
  };
  let current: ClientUpdateStatus = old;
  vi.mocked(clientUpdatesApi.status).mockImplementation(async () => ({
    ...current,
  }));
  let finishCheck!: (value: ClientUpdateStatus) => void;
  vi.mocked(clientUpdatesApi.check).mockReturnValue(
    new Promise((resolve) => {
      finishCheck = resolve;
    }),
  );
  vi.mocked(clientUpdatesApi.download).mockImplementation(async () => {
    current = { ...state, job: { ...job, phase: "downloading" } };
    return current;
  });
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: job.id });
  vi.mocked(installNativeClientUpdate).mockResolvedValue();
  render(<ClientUpdateNotice />);
  await screen.findByRole("button", { name: "clientUpdates.viewUpdate" });
  fireEvent(window, new Event("octop:show-client-update"));
  await act(async () => {
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.upgradeIdle" }),
    );
    await Promise.resolve();
  });
  await act(async () => {
    finishCheck(old);
  });
  expect(
    screen.getByText("clientUpdates.phases.downloading"),
  ).toBeInTheDocument();
  expect(screen.getByText("clientUpdates.scheduledIdle")).toBeInTheDocument();
  vi.mocked(clientUpdatesApi.check).mockResolvedValue({ ...state, job });
  fireEvent(window, new Event("octop:show-client-update"));
  await waitFor(() =>
    expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id),
  );
});

it("does not restore idle consent cancelled while the download request was pending", async () => {
  let finish!: (value: ClientUpdateStatus) => void;
  vi.mocked(clientUpdatesApi.download).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.upgradeIdle" }),
  );
  fireEvent.click(
    await screen.findByRole("button", {
      name: "clientUpdates.cancelScheduled",
    }),
  );
  await act(async () => {
    finish({ ...state, job });
  });
  expect(screen.queryByText("clientUpdates.scheduledIdle")).toBeNull();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
});

it("requires confirmation to interrupt busy work and queued messages", async () => {
  queueState.queued = true;
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    busy: true,
    job,
  });
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: job.id });
  vi.mocked(installNativeClientUpdate).mockResolvedValue();
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installNow" }),
  );
  expect(
    await screen.findByText("clientUpdates.installNowWarning"),
  ).toBeInTheDocument();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.keepWorking" }),
  );
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.installNow" }),
  );
  fireEvent.click(
    await screen.findByRole("button", {
      name: "clientUpdates.interruptAndInstall",
    }),
  );
  await waitFor(() =>
    expect(clientUpdatesApi.prepare).toHaveBeenCalledExactlyOnceWith(
      job.id,
      true,
    ),
  );
  expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id);
});

it("allows a fresh download when a newer release supersedes completed bytes", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    version: "1.0.3b3.post2026111901",
    job,
  });
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  expect(
    await screen.findByText("clientUpdates.downloadSuperseded"),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "clientUpdates.upgradeIdle" }),
  ).toBeEnabled();
  expect(
    screen.queryByRole("button", { name: "clientUpdates.installNow" }),
  ).toBeNull();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
});

it("keeps the idle schedule when immediate installation is cancelled", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    busy: true,
    job,
  });
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.installNow" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.keepWorking" }),
  );
  expect(screen.getByText("clientUpdates.scheduledIdle")).toBeInTheDocument();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
});

it("does not install a published update without member confirmation", async () => {
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  await screen.findByRole("button", { name: "clientUpdates.upgradeIdle" });
  expect(clientUpdatesApi.download).not.toHaveBeenCalled();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  expect(installNativeClientUpdate).not.toHaveBeenCalled();
});

it("accepts an idle-update schedule without installing while expert work is active", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    busy: true,
    job: {
      id: "a".repeat(32),
      phase: "downloaded",
      downloaded_bytes: 4,
      total_bytes: 4,
      target_version: state.version!,
      error_code: null,
    },
  });
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  expect(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  ).toBeEnabled();
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.installIdle" }),
  );
  expect(
    await screen.findByText("clientUpdates.scheduledIdle"),
  ).toBeInTheDocument();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
});

it("releases the backend reservation when the native installer refuses", async () => {
  const id = "a".repeat(32);
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    job: {
      id,
      phase: "downloaded",
      downloaded_bytes: 4,
      total_bytes: 4,
      target_version: state.version!,
      error_code: null,
    },
  });
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: id });
  vi.mocked(installNativeClientUpdate).mockRejectedValue(
    new Error("native unavailable"),
  );
  vi.mocked(clientUpdatesApi.abort).mockResolvedValue(state);
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  await waitFor(() => expect(clientUpdatesApi.abort).toHaveBeenCalledWith(id));
  expect(clientUpdatesApi.prepare).toHaveBeenCalledWith(id);
});

it("can reopen the dismissed notice from settings and recheck publication", async () => {
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.later" }),
  );
  expect(
    screen.queryByRole("button", { name: "clientUpdates.viewUpdate" }),
  ).toBeNull();
  fireEvent(window, new Event("octop:show-client-update"));
  await screen.findByRole("button", { name: "clientUpdates.upgradeIdle" });
  expect(clientUpdatesApi.check).toHaveBeenCalledOnce();
});

it("continues a confirmed update when work becomes idle, including after closing the dialog", async () => {
  let current = { ...state, busy: true, job };
  vi.mocked(clientUpdatesApi.status).mockImplementation(async () => ({
    ...current,
  }));
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: job.id });
  vi.mocked(installNativeClientUpdate).mockResolvedValue();
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: /close/i }));
  current = { ...current, busy: false };
  await waitFor(
    () =>
      expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id),
    { timeout: 3500 },
  );
});

it("cancels the idle schedule without installing when tasks later finish", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    busy: true,
    job,
  });
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  fireEvent.click(
    await screen.findByRole("button", {
      name: "clientUpdates.cancelScheduled",
    }),
  );
  vi.mocked(clientUpdatesApi.check).mockResolvedValue({
    ...state,
    busy: false,
    job,
  });
  fireEvent(window, new Event("octop:show-client-update"));
  expect(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  ).toBeEnabled();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
});

it.each(["CLIENT_UPDATE_BUSY", "ENTERPRISE_UNAVAILABLE"])(
  "retries an approved idle install after %s without downloading again",
  async (code) => {
    vi.mocked(clientUpdatesApi.status).mockResolvedValue({ ...state, job });
    vi.mocked(clientUpdatesApi.prepare)
      .mockRejectedValueOnce(new Error(JSON.stringify({ error: { code } })))
      .mockResolvedValue({ job_id: job.id });
    vi.mocked(installNativeClientUpdate).mockResolvedValue();
    render(<ClientUpdateNotice />);
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
    );
    await waitFor(() =>
      expect(clientUpdatesApi.prepare).toHaveBeenCalledOnce(),
    );
    expect(screen.getByText("clientUpdates.scheduledIdle")).toBeInTheDocument();
    vi.mocked(clientUpdatesApi.check).mockResolvedValue({ ...state, job });
    fireEvent(window, new Event("octop:show-client-update"));
    await waitFor(() =>
      expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id),
    );
    expect(clientUpdatesApi.download).not.toHaveBeenCalled();
  },
);

it("keeps consent through a temporary catalog error and a page reload", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({
    ...state,
    job,
    busy: true,
  });
  vi.mocked(clientUpdatesApi.prepare).mockResolvedValue({ job_id: job.id });
  vi.mocked(installNativeClientUpdate).mockResolvedValue();
  const first = render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  vi.mocked(clientUpdatesApi.check).mockResolvedValue({
    ...state,
    job,
    available: false,
    version: null,
    error_code: "ENTERPRISE_UNAVAILABLE",
  });
  await act(async () => {
    fireEvent(window, new Event("octop:show-client-update"));
  });
  expect(screen.getByText("clientUpdates.scheduledIdle")).toBeInTheDocument();
  expect(screen.queryByText("clientUpdates.downloadSuperseded")).toBeNull();
  expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  first.unmount();
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({ ...state, job });
  render(<ClientUpdateNotice />);
  await waitFor(() =>
    expect(installNativeClientUpdate).toHaveBeenCalledExactlyOnceWith(job.id),
  );
  expect(clientUpdatesApi.download).not.toHaveBeenCalled();
});

it.each(["cancel", "different job", "withdrawn", "account switch"])(
  "does not reuse consent after %s",
  async (reason) => {
    vi.mocked(clientUpdatesApi.status).mockResolvedValue({
      ...state,
      job,
      busy: true,
    });
    const first = render(<ClientUpdateNotice />);
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
    );
    if (reason === "cancel")
      fireEvent.click(
        await screen.findByRole("button", {
          name: "clientUpdates.cancelScheduled",
        }),
      );
    if (reason === "account switch") queueState.userId = 2;
    if (reason === "withdrawn") {
      vi.mocked(clientUpdatesApi.check).mockResolvedValue({
        ...state,
        available: false,
        version: null,
        job,
      });
      await act(async () => {
        fireEvent(window, new Event("octop:show-client-update"));
      });
    }
    first.unmount();
    vi.mocked(clientUpdatesApi.status).mockResolvedValue({
      ...state,
      job: reason === "different job" ? { ...job, id: "b".repeat(32) } : job,
    });
    render(<ClientUpdateNotice />);
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" });
    expect(clientUpdatesApi.prepare).not.toHaveBeenCalled();
  },
);

it("aborts an idle handoff cancelled while prepare is in flight", async () => {
  vi.mocked(clientUpdatesApi.status).mockResolvedValue({ ...state, job });
  let finish!: (ready: { job_id: string }) => void;
  vi.mocked(clientUpdatesApi.prepare).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  vi.mocked(clientUpdatesApi.abort).mockResolvedValue({ ...state, job });
  render(<ClientUpdateNotice />);
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.viewUpdate" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "clientUpdates.installIdle" }),
  );
  await waitFor(() => expect(clientUpdatesApi.prepare).toHaveBeenCalledOnce());
  fireEvent.click(
    await screen.findByRole("button", {
      name: "clientUpdates.cancelScheduled",
    }),
  );
  await act(async () => {
    finish({ job_id: job.id });
  });
  expect(clientUpdatesApi.abort).toHaveBeenCalledExactlyOnceWith(job.id);
  expect(installNativeClientUpdate).not.toHaveBeenCalled();
});
