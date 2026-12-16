import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { browserApi } from "../../../api/modules/browser";
import { ChromeBrowserSetup } from "./ChromeBrowserSetup";

afterEach(() => vi.restoreAllMocks());

it("prompts to install missing Chrome and opens the saved private browser after installation", async () => {
  vi.spyOn(browserApi, "chromeDevToolsStatus").mockResolvedValue({
    desktop: true,
    runtime_ready: true,
    chrome_source: null,
    chrome_version: null,
  });
  const install = vi
    .spyOn(browserApi, "installChromeDevToolsBrowser")
    .mockResolvedValue({
      desktop: true,
      runtime_ready: true,
      chrome_source: "octop",
      chrome_version: "159.0.8154.59",
    });
  const open = vi
    .spyOn(browserApi, "openChromeDevTools")
    .mockResolvedValue({ ok: true });

  render(<ChromeBrowserSetup instanceId="private-connector" />);
  const installButton = await screen.findByRole("button", {
    name: "connectors.chrome.install",
  });
  expect(screen.getByText("connectors.chrome.missing")).toBeInTheDocument();
  fireEvent.click(installButton);
  const openButton = await screen.findByRole("button", {
    name: "connectors.chrome.open",
  });
  expect(install).toHaveBeenCalledTimes(1);
  expect(screen.getByText("connectors.chrome.ready")).toBeInTheDocument();
  fireEvent.click(openButton);
  await waitFor(() => expect(open).toHaveBeenCalledWith("private-connector"));
});
