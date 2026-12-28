import { act, fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import EnterpriseLogin from "./EnterpriseLogin";
import { request } from "../../api/request";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../api/request", () => ({
  getAuthToken: () => "previous-session",
  request: vi.fn(),
}));

const challenge = {
  login_id: "local-secret-not-for-the-address-bar",
  user_code: "ABCD-EFGH",
  verification_uri: "https://company.example/enterprise/approve",
  direct_login_uri: "https://company.example/api/enterprise/feishu/start",
  expires_at: 2000000000,
  interval: 3,
};

describe("Feishu desktop sign-in", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(window, "open").mockReturnValue(null);
    vi.mocked(request).mockReset().mockResolvedValue({ status: "pending" });
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(window.open).mockRestore();
  });

  async function start(direct = true) {
    const success = vi.fn();
    vi.mocked(request).mockResolvedValueOnce({
      ...challenge,
      direct_login_uri: direct ? challenge.direct_login_uri : undefined,
    });
    render(
      <StrictMode>
        <EnterpriseLogin onSuccess={success} />
      </StrictMode>,
    );
    expect(request).not.toHaveBeenCalled();
    expect(window.open).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "enterprise.signIn" }),
      );
    });
    return success;
  }

  it("opens Feishu once and enters chat without linking a saved session", async () => {
    const success = await start();
    expect(request).toHaveBeenCalledExactlyOnceWith("/auth/enterprise/start", {
      method: "POST",
      body: JSON.stringify({
        name: "enterprise.deviceName",
        bind_current: false,
      }),
    });
    const url = challenge.direct_login_uri + "?code=ABCDEFGH";
    expect(window.open).toHaveBeenCalledExactlyOnceWith(
      url,
      "_blank",
      "noopener,noreferrer",
    );
    expect(screen.getByRole("status")).toHaveTextContent("enterprise.waiting");
    expect(
      screen.getByRole("link", { name: "enterprise.openCenter" }),
    ).toHaveAttribute("href", url);
    expect(document.body.textContent).not.toContain(challenge.user_code);
    expect(document.body.textContent).not.toContain(challenge.login_id);
    vi.mocked(request).mockResolvedValueOnce({
      status: "approved",
      access_token: "feishu-session",
      user: { locale: "zh" },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(request).toHaveBeenCalledTimes(2);
    expect(request).toHaveBeenLastCalledWith("/auth/enterprise/poll", {
      method: "POST",
      body: JSON.stringify({ login_id: challenge.login_id, confirmed: false }),
    });
    expect(success).toHaveBeenCalledExactlyOnceWith("feishu-session", "zh");
  });

  it("carries the code automatically for a legacy center", async () => {
    await start(false);
    expect(window.open).toHaveBeenCalledExactlyOnceWith(
      challenge.verification_uri + "?code=ABCDEFGH",
      "_blank",
      "noopener,noreferrer",
    );
    expect(document.body.textContent).not.toContain(challenge.user_code);
  });

  it("stops polling when cancelled", async () => {
    await start();
    fireEvent.click(screen.getByRole("button", { name: "enterprise.cancel" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(request).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("button", { name: "enterprise.signIn" }),
    ).toBeVisible();
  });

  it.each([
    ["expired", "enterprise.expired"],
    ["confirm", "enterprise.failed"],
  ])(
    "returns to Feishu on %s without approving or replaying a local association",
    async (status, message) => {
      const success = await start();
      vi.mocked(request).mockResolvedValueOnce({
        status,
        local_name: "Old account",
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30000);
      });
      expect(success).not.toHaveBeenCalled();
      expect(request).toHaveBeenCalledTimes(2);
      expect(screen.getByRole("alert")).toHaveTextContent(message);
      expect(
        screen.getByRole("button", { name: "enterprise.signIn" }),
      ).toBeVisible();
      expect(screen.queryByText("Old account")).toBeNull();
    },
  );
});
