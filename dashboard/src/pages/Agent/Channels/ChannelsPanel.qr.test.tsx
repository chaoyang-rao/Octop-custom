import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../api/request", () => ({ request: vi.fn() }));

import { request } from "../../../api/request";
import { loadFormDraft, saveFormDraft } from "../../../utils/formDraft";
import ChannelsPanel from "./ChannelsPanel";

const api = vi.mocked(request, true);
let interval: ReturnType<typeof vi.spyOn>;
afterEach(() => interval?.mockRestore());

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  api.mockImplementation(async (_url, init) => {
    if (init?.method === "POST") return new Promise(() => {});
    return [];
  });
});

async function openDingtalkManual() {
  render(<ChannelsPanel agentId="ag1" />);
  await userEvent.click(
    (await screen.findAllByText("channels.label_dingtalk"))[0],
  );
  await userEvent.click(await screen.findByText("channels.manualConfig"));
}

async function selectKind(label: string) {
  await userEvent.click(screen.getByRole("combobox"));
  await userEvent.click(
    await screen.findByText(label, {
      selector: ".ant-select-item-option-content",
    }),
  );
}

describe("channel QR lifecycle (#2314)", () => {
  async function openFeishuQr(url: string) {
    api.mockImplementation(async (path, init) => {
      if (path.endsWith("feishu/bot-creator/start"))
        return { status: "started", pid: 123 };
      if (path.endsWith("feishu/bot-creator/poll"))
        return { status: "running", events: [], qr_url: url };
      if (init?.method === "POST") return {};
      return [];
    });
    interval = vi.spyOn(globalThis, "setInterval");
    render(<ChannelsPanel agentId="ag1" />);
    await userEvent.click(
      (await screen.findAllByText("channels.label_feishu"))[0],
    );
    await waitFor(() =>
      expect(interval).toHaveBeenCalledWith(expect.any(Function), 1500),
    );
    const poll = interval.mock.calls.find(
      ([, delay]) => delay === 1500,
    )![0] as () => Promise<void>;
    await act(async () => {
      await poll();
    });
  }

  it("offers the same official authorization URL without requiring a phone scan", async () => {
    const url =
      "https://open.feishu.cn/page/launcher?user_code=example-device&source=python-sdk%2Foctop";
    await openFeishuQr(url);
    const link = screen.getByRole("link", {
      name: "channels.feishuOpenAuthorization",
    });
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("target", "_blank");
    expect(
      screen.getByRole("img", { name: "channels.feishuQrStep2" }),
    ).toBeInTheDocument();
    const copy = vi.fn().mockResolvedValue(undefined);
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: copy },
    });
    try {
      fireEvent.click(
        screen.getByRole("button", {
          name: "channels.feishuCopyAuthorization",
        }),
      );
      await waitFor(() => expect(copy).toHaveBeenCalledExactlyOnceWith(url));
      expect(
        await screen.findByRole("button", { name: "common.copied" }),
      ).toBeInTheDocument();
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("hides the old authorization link immediately when regenerating the QR flow", async () => {
    await openFeishuQr(
      "https://open.feishu.cn/page/launcher?user_code=old-example",
    );
    api.mockImplementation(async (path) =>
      path.endsWith("feishu/bot-creator/start") ? new Promise(() => {}) : {},
    );
    fireEvent.click(
      screen.getByRole("button", { name: "channels.qrRegenerate" }),
    );
    expect(
      screen.queryByRole("link", { name: "channels.feishuOpenAuthorization" }),
    ).toBeNull();
  });

  it("reports an ended flow without credentials instead of leaving the QR visible", async () => {
    await openFeishuQr(
      "https://open.feishu.cn/page/launcher?user_code=example",
    );
    api.mockImplementation(async (path) =>
      path.endsWith("feishu/bot-creator/poll")
        ? { status: "finished", events: [], return_code: 0 }
        : {},
    );
    const poll = interval.mock.calls.find(
      ([, delay]) => delay === 1500,
    )![0] as () => Promise<void>;
    await act(async () => {
      await poll();
    });
    expect(
      screen.getByText("channels.feishuResultMissing"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: "channels.feishuQrStep2" }),
    ).toBeNull();
  });

  it("shows repeated poll failures without disabling the authorization alternative and recovers", async () => {
    await openFeishuQr(
      "https://open.feishu.cn/page/launcher?user_code=example",
    );
    const poll = interval.mock.calls.find(
      ([, delay]) => delay === 1500,
    )![0] as () => Promise<void>;
    api.mockRejectedValue(new Error("network unavailable"));
    for (let i = 0; i < 3; i++)
      await act(async () => {
        await poll();
      });
    expect(
      screen.getByText("channels.feishuPollUnavailable"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "channels.feishuOpenAuthorization" }),
    ).toBeInTheDocument();
    api.mockResolvedValue({ status: "running", events: [] });
    await act(async () => {
      await poll();
    });
    expect(screen.queryByText("channels.feishuPollUnavailable")).toBeNull();
  });

  it.each([
    "http://open.feishu.cn/page/launcher",
    "https://untrusted.example/",
    "javascript:alert(1)",
  ])("does not expose an external authorization action for %s", async (url) => {
    await openFeishuQr(url);
    expect(
      screen.queryByRole("link", { name: "channels.feishuOpenAuthorization" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: "channels.feishuCopyAuthorization",
      }),
    ).toBeNull();
  });
  it("preserves per-kind drafts and allows switching back while QR generation is pending", async () => {
    await openDingtalkManual();
    await userEvent.type(screen.getByLabelText("Client ID"), "dingtalk-client");
    await selectKind("微信");
    expect(loadFormDraft("channel:new:dingtalk")).toMatchObject({
      kind: "dingtalk",
    });
    expect(loadFormDraft("channel:new:weixin")).toBeNull();
    await waitFor(() =>
      expect(
        api.mock.calls.filter(([url]) =>
          url.endsWith("weixin/qrcode/generate"),
        ),
      ).toHaveLength(1),
    );
    await selectKind("钉钉");
    expect(screen.getByLabelText("Client ID")).toHaveValue("dingtalk-client");
    expect(
      screen.queryByText("channels.weixinQrStep1"),
    ).not.toBeInTheDocument();
    expect(
      api.mock.calls.filter(([url]) => url.endsWith("weixin/qrcode/generate")),
    ).toHaveLength(1);
  });

  it("ignores a mismatched draft left by an earlier channel switch", async () => {
    saveFormDraft("channel:new:dingtalk", { kind: "weixin" });
    await openDingtalkManual();
    expect(screen.getByLabelText("Client ID")).toBeInTheDocument();
    expect(
      screen.queryByText("channels.weixinQrStep1"),
    ).not.toBeInTheDocument();
  });

  it.each(["resolve", "reject"])(
    "ignores a late QR generation %s after cancel and reopen",
    async (outcome) => {
      let resolve!: (value: {
        qrcode_token: string;
        qrcode_url: string;
      }) => void;
      let reject!: (reason: Error) => void;
      api.mockImplementation(async (url, init) => {
        if (url.endsWith("weixin/qrcode/generate"))
          return new Promise((res, rej) => {
            resolve = res;
            reject = rej;
          });
        if (init?.method === "POST") return new Promise(() => {});
        return [];
      });
      interval = vi.spyOn(globalThis, "setInterval");
      await openDingtalkManual();
      await selectKind("微信");
      await waitFor(() =>
        expect(
          api.mock.calls.filter(([url]) =>
            url.endsWith("weixin/qrcode/generate"),
          ),
        ).toHaveLength(1),
      );
      await userEvent.click(
        screen.getByRole("button", { name: "common.cancel" }),
      );
      await userEvent.click(
        (await screen.findAllByText("channels.label_dingtalk"))[0],
      );
      await act(async () => {
        if (outcome === "resolve")
          resolve({
            qrcode_token: "stale",
            qrcode_url: "https://example.com/stale",
          });
        else reject(new Error("stale QR failure"));
      });
      expect(screen.queryByText("stale QR failure")).not.toBeInTheDocument();
      expect(interval).not.toHaveBeenCalledWith(expect.any(Function), 3000);
      expect(
        screen.queryByText("channels.weixinQrStep1"),
      ).not.toBeInTheDocument();
    },
  );

  it("discards a pending poll success after switching back to manual DingTalk", async () => {
    let resolvePoll!: (value: { status: string; token: string }) => void;
    api.mockImplementation(async (url, init) => {
      if (url.endsWith("weixin/qrcode/generate"))
        return { qrcode_token: "qr1", qrcode_url: "https://example.com/qr1" };
      if (url.endsWith("weixin/qrcode/poll"))
        return new Promise((resolve) => {
          resolvePoll = resolve;
        });
      if (init?.method === "POST") return new Promise(() => {});
      return [];
    });
    interval = vi.spyOn(globalThis, "setInterval");
    await openDingtalkManual();
    await selectKind("微信");
    await waitFor(() =>
      expect(interval).toHaveBeenCalledWith(expect.any(Function), 3000),
    );
    const poll = interval.mock.calls.find(
      ([, delay]) => delay === 3000,
    )![0] as () => Promise<void>;
    let pending!: Promise<void>;
    act(() => {
      pending = poll();
    });
    await selectKind("钉钉");
    await act(async () => {
      resolvePoll({ status: "success", token: "stale-token" });
      await pending;
    });
    expect(screen.getByLabelText("Client ID")).toBeInTheDocument();
    expect(
      api.mock.calls.filter(
        ([url, init]) =>
          url === "/agents/ag1/channels" && init?.method === "POST",
      ),
    ).toHaveLength(0);
    const pollCalls = api.mock.calls.filter(([url]) =>
      url.endsWith("weixin/qrcode/poll"),
    ).length;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3100));
    });
    expect(
      api.mock.calls.filter(([url]) => url.endsWith("weixin/qrcode/poll")),
    ).toHaveLength(pollCalls);
  });
});
