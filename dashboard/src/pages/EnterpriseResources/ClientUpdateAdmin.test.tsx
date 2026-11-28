import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import ClientUpdateAdmin from "./ClientUpdateAdmin";
import {
  clientUpdatesApi,
  type ClientUpdateAdmin as AdminState,
} from "../../api/modules/clientUpdates";
import { enterpriseMcpApi } from "../../api/modules/enterpriseMcp";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../api/modules/clientUpdates", () => ({
  clientUpdatesApi: {
    admin: vi.fn(),
    releases: vi.fn(),
    import: vi.fn(),
    publish: vi.fn(),
    withdraw: vi.fn(),
  },
}));
vi.mock("../../api/modules/enterpriseMcp", () => ({
  enterpriseMcpApi: { members: vi.fn() },
}));
const option = {
  tag: "custom-1.0.3b3-20261126.1",
  version: "1.0.3b3.post2026112601",
  source_commit: "a".repeat(40),
  notes: "Combined release",
};
const state: AdminState = {
  etag: "b".repeat(64),
  revision: 1,
  signing_configured: true,
  draft: { ...option, companion: { ...option, version: "0.10.0" } },
  published: null,
  history: [],
  devices: [],
};
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue(state);
  vi.mocked(clientUpdatesApi.publish).mockResolvedValue(state);
  vi.mocked(clientUpdatesApi.withdraw).mockResolvedValue(state);
  vi.mocked(clientUpdatesApi.releases).mockResolvedValue([option]);
  vi.mocked(enterpriseMcpApi.members).mockResolvedValue([]);
});
it("publishes the selected client and companion together with one audience and one revision check", async () => {
  render(<ClientUpdateAdmin />);
  expect(await screen.findByText(/0\.10\.0/)).toBeInTheDocument();
  fireEvent.click(
    await screen.findByRole("button", {
      name: "clientUpdates.publishTogether",
    }),
  );
  expect(clientUpdatesApi.publish).not.toHaveBeenCalled();
  fireEvent.click(
    within(await screen.findByRole("dialog")).getByRole("button", {
      name: "common.confirm",
    }),
  );
  await waitFor(() =>
    expect(clientUpdatesApi.publish).toHaveBeenCalledExactlyOnceWith(
      state.etag,
      [],
    ),
  );
  expect(clientUpdatesApi.import).not.toHaveBeenCalled();
});

it("does not publish an empty selected audience as all members", async () => {
  render(<ClientUpdateAdmin />);
  await screen.findByText(/0\.10\.0/);
  fireEvent.click(
    screen.getByRole("radio", { name: "clientUpdates.scopeSelected" }),
  );
  expect(
    screen.getByRole("button", { name: "clientUpdates.publishTogether" }),
  ).toBeDisabled();
  expect(clientUpdatesApi.publish).not.toHaveBeenCalled();
});

it("keeps a previously restricted audience and the server etag during publication", async () => {
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue({
    ...state,
    published: {
      release: {
        ...option,
        revision: 1,
        published_at: 100,
        enabled: true,
        allowed_subjects: ["member-one"],
      },
    },
  });
  vi.mocked(enterpriseMcpApi.members).mockResolvedValue([
    { subject: "member-one", display_name: "Member One" },
  ] as never);
  render(<ClientUpdateAdmin />);
  await screen.findByText(/0\.10\.0/);
  expect(
    screen.getByRole("radio", { name: "clientUpdates.scopeSelected" }),
  ).toBeChecked();
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.publishTogether" }),
  );
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("Member One")).toBeInTheDocument();
  fireEvent.click(
    within(dialog).getByRole("button", { name: "common.confirm" }),
  );
  await waitFor(() =>
    expect(clientUpdatesApi.publish).toHaveBeenCalledWith(state.etag, [
      "member-one",
    ]),
  );
});

it("filters actual device rows by product, status and keyword and retains raw errors in details", async () => {
  const device = {
    product: "octop-desktop" as const,
    device_id: "a",
    user_id: 1,
    display_name: "Member A",
    device_name: "WINDOWS-A",
    platform: "windows-amd64",
    current_version: "1.0.0",
    target_version: option.version,
    phase: "rolled_back" as const,
    last_seen_at: 100,
    error_code: "UNKNOWN_HASH_ERROR",
  };
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue({
    ...state,
    devices: [
      device,
      {
        ...device,
        device_id: "b",
        display_name: "Member B",
        device_name: "MAC-B",
        error_code: null,
        phase: "waiting_idle",
      },
      {
        ...device,
        product: "octop-companion",
        device_id: "c",
        display_name: "Member C",
      },
    ],
  });
  render(<ClientUpdateAdmin />);
  await screen.findByText("WINDOWS-A");
  expect(screen.queryByText("Member C")).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: /clientUpdates.filters.attention/ }),
  );
  expect(screen.queryByText("MAC-B")).toBeNull();
  fireEvent.change(
    screen.getByRole("searchbox", { name: "clientUpdates.searchDevices" }),
    { target: { value: "hash" } },
  );
  expect(screen.getByText("UNKNOWN_HASH_ERROR")).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.details" }),
  );
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("UNKNOWN_HASH_ERROR")).toBeInTheDocument();
  expect(within(dialog).getByText("windows-amd64")).toBeInTheDocument();
  fireEvent.click(within(dialog).getByRole("button", { name: /close/i }));
  fireEvent.click(
    screen.getByRole("radio", { name: "clientUpdates.companionProduct" }),
  );
  await waitFor(() => expect(screen.getByText("Member C")).toBeInTheDocument());
  expect(within(screen.getByRole("table")).queryByText("Member A")).toBeNull();
  expect(clientUpdatesApi.publish).not.toHaveBeenCalled();
});

it("separates a withdrawn release from a publishable draft and explains the disabled withdrawal", async () => {
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue({
    ...state,
    published: {
      release: {
        ...option,
        revision: 1,
        published_at: 100,
        enabled: false,
        allowed_subjects: [],
      },
    },
  });
  render(<ClientUpdateAdmin />);
  expect(
    await screen.findByText("clientUpdates.noActiveRelease"),
  ).toBeInTheDocument();
  expect(screen.getByText("clientUpdates.withdrawn")).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "clientUpdates.withdraw" }),
  ).toBeDisabled();
  expect(
    screen.getByRole("button", { name: "clientUpdates.publishTogether" }),
  ).toBeEnabled();
});

it("shows read failures without offering publishing or invented device rows", async () => {
  vi.mocked(clientUpdatesApi.admin).mockRejectedValue(new Error("offline"));
  render(<ClientUpdateAdmin />);
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "clientUpdates.publish" }),
  ).toBeDisabled();
  expect(
    screen.getAllByText("clientUpdates.loadFailedHint").length,
  ).toBeGreaterThan(0);
});

it("requires confirmation before withdrawing the active release", async () => {
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue({
    ...state,
    published: {
      release: {
        ...option,
        revision: 2,
        published_at: 100,
        enabled: true,
        allowed_subjects: [],
      },
    },
  });
  render(<ClientUpdateAdmin />);
  await screen.findByText("clientUpdates.active");
  fireEvent.click(
    screen.getByRole("button", { name: "clientUpdates.withdraw" }),
  );
  expect(clientUpdatesApi.withdraw).not.toHaveBeenCalled();
  fireEvent.click(
    within(await screen.findByRole("dialog")).getByRole("button", {
      name: "common.confirm",
    }),
  );
  await waitFor(() =>
    expect(clientUpdatesApi.withdraw).toHaveBeenCalledExactlyOnceWith(
      state.etag,
    ),
  );
});

it("reloads both state and members after initial failure and restores the restricted audience", async () => {
  vi.mocked(clientUpdatesApi.admin)
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({
      ...state,
      published: {
        release: {
          ...option,
          revision: 2,
          published_at: 100,
          enabled: true,
          allowed_subjects: ["member-one"],
        },
      },
    });
  vi.mocked(enterpriseMcpApi.members).mockResolvedValue([
    { subject: "member-one", display_name: "Member One" },
  ] as never);
  render(<ClientUpdateAdmin />);
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "common.refresh" }));
  await waitFor(() =>
    expect(
      screen.getByRole("radio", { name: "clientUpdates.scopeSelected" }),
    ).toBeChecked(),
  );
  expect(enterpriseMcpApi.members).toHaveBeenCalledTimes(2);
  expect(clientUpdatesApi.publish).not.toHaveBeenCalled();
});
it("clearly marks a legacy client-only draft instead of claiming that it includes the companion", async () => {
  vi.mocked(clientUpdatesApi.admin).mockResolvedValue({
    ...state,
    draft: option,
  });
  render(<ClientUpdateAdmin />);
  expect(
    await screen.findByText("clientUpdates.companionMissing"),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "clientUpdates.publishTogether" }),
  ).toBeNull();
});
