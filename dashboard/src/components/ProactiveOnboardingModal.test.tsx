import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createInstance } from "i18next";
import { I18nextProvider } from "react-i18next";
import { Link, MemoryRouter } from "react-router-dom";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  proactiveOnboardingApi as api,
  type EligibleOnboarding,
  type FeishuDeviceAttempt,
  type OnboardingStatus,
} from "../api/modules/proactiveOnboarding";
import { useProactiveOnboarding } from "../context/ProactiveOnboardingContext";
import { useDesktopChromeStyle } from "../hooks/useDesktopChrome";
import { useCurrentUser } from "../hooks/useCurrentUser";
import en from "../locales/en.json";
import { copyText } from "../utils/copyText";
import { ProactiveOnboardingHost } from "./ProactiveOnboardingModal";

vi.mock("react-i18next", async (importOriginal) => await importOriginal());

vi.mock("../hooks/useDesktopChrome", () => ({
  useDesktopChromeStyle: vi.fn(),
}));
vi.mock("../hooks/useCurrentUser", () => ({ useCurrentUser: vi.fn() }));
vi.mock("../utils/copyText", () => ({ copyText: vi.fn() }));

const i18n = createInstance();
const APP_ID = "cli_0123456789abcdef";
const SECRET = "mock-secret-only";
const ROOT = "https://open.feishu.cn/app";
const boundLinks = {
  create: ROOT,
  permissions: `${ROOT}/${APP_ID}/auth`,
  events: `${ROOT}/${APP_ID}/event`,
};
const quiet: OnboardingStatus = { eligible: false, auto_prompt: false };
const user = { id: 7, username: "first" } as NonNullable<
  ReturnType<typeof useCurrentUser>
>;

function eligible(
  overrides: Partial<EligibleOnboarding> = {},
): EligibleOnboarding {
  return {
    eligible: true,
    mode: "cloud",
    auto_prompt: true,
    status: "not_started",
    push_time: "08:30",
    permissions: {
      scopes: {
        tenant: ["im:message:send_as_bot", "im:message.p2p_msg:readonly"],
        user: Array.from({ length: 15 }, (_, index) => `test:scope:${index}`),
      },
    },
    links: { create: ROOT },
    ws_connected: false,
    dm_verified: false,
    card_verified: false,
    welcome_sent: false,
    welcome_uncertain: false,
    ...overrides,
  };
}

function Entry() {
  const entry = useProactiveOnboarding();
  return (
    <>
      {entry && <button onClick={entry.open}>Settings entry</button>}
      <Link to="/chat">Open chat</Link>
    </>
  );
}

function view(path = "/chat") {
  return (
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={[path]}>
        <ProactiveOnboardingHost>
          <Entry />
        </ProactiveOnboardingHost>
      </MemoryRouter>
    </I18nextProvider>
  );
}

async function click(name: string) {
  fireEvent.click(await screen.findByRole("button", { name }));
}

describe("desktop Feishu onboarding", () => {
  beforeAll(async () => {
    await i18n.init({ lng: "en", resources: { en: { translation: en } } });
  });

  beforeEach(() => {
    sessionStorage.clear();
    vi.stubGlobal("matchMedia", (media: string) => ({
      media,
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }));
    const getComputedStyle = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((element) =>
      getComputedStyle(element),
    );
    vi.mocked(useDesktopChromeStyle).mockReturnValue("mac");
    vi.mocked(useCurrentUser).mockReturnValue(user);
    vi.spyOn(api, "status").mockResolvedValue(eligible());
    vi.spyOn(api, "refresh").mockResolvedValue(
      eligible({ auto_prompt: false }),
    );
    vi.mocked(copyText).mockResolvedValue(true);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("does not ask for eligibility or show a setting in the browser", () => {
    vi.mocked(useDesktopChromeStyle).mockReturnValue(null);
    render(view());
    expect(api.status).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Settings entry" }),
    ).not.toBeInTheDocument();
  });

  it("stays silent for an ineligible account", async () => {
    vi.mocked(api.status).mockResolvedValue(quiet);
    render(view());
    await waitFor(() => expect(api.status).toHaveBeenCalled());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Settings entry" }),
    ).not.toBeInTheDocument();
  });

  it.each(["/companion", "/admin/advanced", "/enterprise/admin", "/login"])(
    "never auto-prompts in %s and opens when the user enters the main workspace",
    async (path) => {
      render(view(path));
      await screen.findByRole("button", { name: "Settings entry" });
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("link", { name: "Open chat" }));
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
    },
  );

  it("opens automatically once and restores through settings after a fresh status check", async () => {
    const first = render(view());
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    first.unmount();
    render(view());
    await screen.findByRole("button", { name: "Settings entry" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await click("Settings entry");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(api.refresh).toHaveBeenCalledOnce();
  });

  it("copies precisely the server's permission JSON and the approved console link", async () => {
    const data = eligible();
    render(view());
    expect(
      await screen.findByRole("link", {
        name: "Open Feishu Developer Console",
      }),
    ).toHaveAttribute("href", ROOT);
    await click("Copy permissions JSON");
    expect(copyText).toHaveBeenCalledWith(
      JSON.stringify(data.permissions, null, 2),
    );
    await click("Copy console link");
    expect(copyText).toHaveBeenCalledWith(ROOT);
  });

  it.each([
    "https://open.feishu.cn.attacker.example/app",
    "http://open.feishu.cn/app",
    "https://someone@open.feishu.cn/app",
    "https://open.feishu.cn:8443/app",
    "https://open.feishu.cn/app?next=https://attacker.example",
  ])("does not render or copy an unsafe console URL (%s)", async (url) => {
    vi.mocked(api.status).mockResolvedValue(
      eligible({ links: { create: url } }),
    );
    render(view());
    await screen.findByRole("dialog");
    expect(
      screen.queryByRole("link", { name: "Open Feishu Developer Console" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy console link" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["Remind me in 24 hours", "snooze"],
    ["Don’t show automatically", "dismiss"],
  ] as const)("uses the %s transition", async (label, operation) => {
    const mutation = vi
      .spyOn(api, operation)
      .mockResolvedValue(eligible({ auto_prompt: false }));
    render(view());
    await click(label);
    expect(mutation).toHaveBeenCalledOnce();
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await click("Settings entry");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it.each(["cloud", "local"] as const)(
    "completes the %s flow without retaining the secret",
    async (mode) => {
      vi.mocked(api.status).mockResolvedValue(eligible({ mode }));
      let resolveBind!: (result: OnboardingStatus) => void;
      const bind = vi.spyOn(api, "bind").mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveBind = resolve;
          }),
      );
      const device: FeishuDeviceAttempt = {
        attempt_id: "opaque-attempt",
        status: "pending",
        verification_url:
          "https://accounts.feishu.cn/device?user_code=DEMO-0000",
        user_code: "DEMO-0000",
        expires_at: Math.floor(Date.now() / 1000) + 600,
        sources: {},
      };
      vi.spyOn(api, "oauthStart").mockResolvedValue(device);
      const pollDevice = vi.spyOn(api, "oauthStatus").mockResolvedValue({
        ...device,
        status: "awaiting_confirmation",
        verification_url: null,
        user_code: null,
        sources: {
          calendar: true,
          meetings: true,
          messages: true,
          tasks: true,
        },
      });
      const verified = eligible({
        mode,
        status: "events_verified",
        links: boundLinks,
        ws_connected: true,
        dm_verified: true,
      });
      vi.mocked(api.refresh).mockResolvedValue(verified);
      render(view());
      expect(
        await screen.findByText(en.proactiveOnboarding.mode[mode].label),
      ).toBeInTheDocument();
      expect(
        screen.getByText(en.proactiveOnboarding.mode[mode].description),
      ).toBeInTheDocument();
      await click("Next, connect bot");
      const secret = screen.getByLabelText("App Secret");
      fireEvent.change(screen.getByLabelText("App ID"), {
        target: { value: APP_ID },
      });
      fireEvent.change(secret, { target: { value: SECRET } });
      fireEvent.click(
        screen.getByRole("button", { name: "Connect and verify" }),
      );
      expect(secret).toHaveValue("");
      expect(bind).toHaveBeenCalledWith(
        { app_id: APP_ID, app_secret: SECRET },
        mode,
        expect.any(AbortSignal),
      );
      await act(async () =>
        resolveBind(
          eligible({
            mode,
            status: "channel_bound",
            links: boundLinks,
            ws_connected: true,
          }),
        ),
      );
      expect(
        screen.getByRole("button", { name: "Next, authorize" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("link", { name: "Open Events & Callbacks" }),
      ).toHaveAttribute("href", boundLinks.events);
      await click("Refresh status");
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Next, authorize" }),
        ).toBeEnabled(),
      );
      await click("Next, authorize");
      await click("Request 15 read-only permissions");
      expect(await screen.findByText("DEMO-0000")).toBeInTheDocument();
      expect(
        screen.getByRole("link", { name: "Confirm in Feishu" }),
      ).toHaveAttribute("href", device.verification_url);
      await click("Copy user code");
      expect(copyText).toHaveBeenCalledWith("DEMO-0000");
      vi.mocked(api.refresh).mockResolvedValue({
        ...verified,
        status: "oauth_ready",
        welcome_sent: true,
      });
      await waitFor(
        () =>
          expect(pollDevice).toHaveBeenCalledWith(
            device.attempt_id,
            mode,
            expect.any(AbortSignal),
          ),
        { timeout: 3500 },
      );
      expect(
        await screen.findByText(
          /Check your Feishu direct message/,
          {},
          { timeout: 3500 },
        ),
      ).toBeInTheDocument();
      expect(screen.getAllByText("Verified")).toHaveLength(4);
      vi.mocked(api.refresh).mockResolvedValue({
        ...verified,
        status: "ready",
        welcome_sent: true,
        card_verified: true,
      });
      await click("Refresh status");
      expect(
        await screen.findByRole("heading", {
          name: "Personal reminders enabled",
        }),
      ).toBeInTheDocument();
    },
    12_000,
  );

  it("stops waiting, retries an expired request, and drops an untrusted authorization URL", async () => {
    const start = vi.spyOn(api, "oauthStart");
    start.mockResolvedValueOnce({
      attempt_id: "cancel-test",
      status: "pending",
      verification_url: "https://accounts.feishu.cn.example.com/device",
      user_code: "DEMO-0000",
      expires_at: Math.floor(Date.now() / 1000) + 600,
      sources: {},
    });
    start.mockResolvedValueOnce({
      attempt_id: "expired-test",
      status: "pending",
      verification_url: null,
      user_code: "EXPIRED",
      expires_at: 1,
      sources: {},
    });
    vi.mocked(api.status).mockResolvedValue(
      eligible({
        status: "events_verified",
        dm_verified: true,
        ws_connected: true,
        links: boundLinks,
      }),
    );
    render(view());
    await click("Request 15 read-only permissions");
    expect(await screen.findByText("DEMO-0000")).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Confirm in Feishu" }),
    ).not.toBeInTheDocument();
    await click("Stop waiting");
    expect(screen.queryByText("DEMO-0000")).not.toBeInTheDocument();
    await click("Start authorization again");
    expect(
      await screen.findByText(
        "The user code expired. Start authorization again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("EXPIRED")).not.toBeInTheDocument();
  });

  it("keeps a local binding quiet and offers a separate migration action", async () => {
    const local = eligible({
      status: "already_onboarded_local",
      local_migration_available: true,
    });
    vi.mocked(api.status).mockResolvedValue(local);
    vi.mocked(api.refresh).mockResolvedValue(local);
    vi.spyOn(api, "migrateCloud").mockResolvedValue(
      eligible({ status: "channel_bound", links: boundLinks }),
    );
    render(view());
    await screen.findByRole("button", { name: "Settings entry" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await click("Settings entry");
    await click("Move to cloud");
    expect(
      screen.getByText(/Disable the existing Feishu connection/),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("App ID"), {
      target: { value: APP_ID },
    });
    fireEvent.change(screen.getByLabelText("App Secret"), {
      target: { value: SECRET },
    });
    await click("Connect and verify");
    expect(api.migrateCloud).toHaveBeenCalledOnce();
  });

  it("pauses and resumes a completed connection from settings", async () => {
    const ready = eligible({
      status: "ready",
      auto_prompt: false,
      links: boundLinks,
      ws_connected: true,
    });
    const paused = { ...ready, status: "paused" } as const;
    vi.mocked(api.status).mockResolvedValue(ready);
    vi.mocked(api.refresh).mockResolvedValue(ready);
    vi.spyOn(api, "pause").mockResolvedValue(paused);
    vi.spyOn(api, "resume").mockResolvedValue(ready);
    render(view());
    await click("Settings entry");
    await click("Pause reminders");
    expect(
      await screen.findByRole("heading", { name: "Personal reminders paused" }),
    ).toBeInTheDocument();
    await click("Resume reminders");
    expect(
      await screen.findByRole("heading", {
        name: "Personal reminders enabled",
      }),
    ).toBeInTheDocument();
  });

  it("clears the in-flight request and credential form when the current account changes", async () => {
    const bind = vi
      .spyOn(api, "bind")
      .mockImplementation(() => new Promise(() => undefined));
    const root = render(view());
    await click("Next, connect bot");
    fireEvent.change(screen.getByLabelText("App ID"), {
      target: { value: APP_ID },
    });
    fireEvent.change(screen.getByLabelText("App Secret"), {
      target: { value: SECRET },
    });
    await click("Connect and verify");
    const signal = bind.mock.calls[0][2]!;
    expect(signal.aborted).toBe(false);
    vi.mocked(api.status).mockResolvedValue(quiet);
    vi.mocked(useCurrentUser).mockReturnValue({
      ...user,
      id: 8,
      username: "second",
    });
    root.rerender(view());
    expect(signal.aborted).toBe(true);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.queryByLabelText("App Secret")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Settings entry" }),
    ).not.toBeInTheDocument();
  });
});
