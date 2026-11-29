import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { UpdateNotice } from "../../../../desktop-companion/web/UpdateNotice";
import { native } from "../../../../desktop-companion/web/bridge";

vi.mock("../../../../desktop-companion/web/bridge", () => ({
  native: vi.fn(),
}));
const downloaded = {
  id: "a".repeat(32),
  phase: "downloaded",
  downloaded_bytes: 100,
  total_bytes: 100,
  error_code: null,
};
const available = {
  supported: true,
  available: true,
  current_version: "0.10.14",
  version: "0.10.15",
  revision: 4,
  notes: "Independent Dora update",
  busy: false,
  job: null as typeof downloaded | null,
};
let current = { ...available };
beforeEach(() => {
  vi.clearAllMocks();
  current = { ...available };
  vi.mocked(native).mockImplementation(async (op) => {
    if (op === "updateStatus" || op === "updateDownload") return current;
    return null;
  });
});

it("notifies the companion itself once for a published version without installing", async () => {
  render(<UpdateNotice authenticated settings={false} />);
  expect(await screen.findByText(/0.10.15 可更新/)).toBeInTheDocument();
  await waitFor(() => expect(native).toHaveBeenCalledWith("updateNotify"));
  expect(native).not.toHaveBeenCalledWith("updateInstall", expect.anything());
  fireEvent.click(screen.getByRole("button", { name: "稍后提醒" }));
  expect(screen.queryByText(/可更新/)).toBeNull();
});

it("waits for both backend work and local pending messages after confirmation", async () => {
  current = { ...available, busy: true, job: downloaded };
  const view = render(
    <UpdateNotice authenticated settings={false} conversationBusy />,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "空闲时重启并更新" }),
  );
  expect(native).not.toHaveBeenCalledWith("updateInstall", expect.anything());
  current = { ...current, busy: false };
  await waitFor(
    () => expect(screen.getByText(/更新已下载/)).toBeInTheDocument(),
    { timeout: 3000 },
  );
  expect(native).not.toHaveBeenCalledWith("updateInstall", expect.anything());
  view.rerender(
    <UpdateNotice authenticated settings={false} conversationBusy={false} />,
  );
  await waitFor(() =>
    expect(native).toHaveBeenCalledWith("updateInstall", {
      jobId: downloaded.id,
    }),
  );
});

it("cancels a pending idle update and does not apply it after work finishes", async () => {
  current = { ...available, busy: true, job: downloaded };
  const view = render(<UpdateNotice authenticated settings={false} />);
  fireEvent.click(
    await screen.findByRole("button", { name: "空闲时重启并更新" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "取消等待" }));
  view.rerender(<UpdateNotice authenticated settings />);
  current = { ...current, busy: false };
  fireEvent.click(await screen.findByRole("button", { name: "取消更新" }));
  expect(native).not.toHaveBeenCalledWith("updateInstall", expect.anything());
});

it("does not reuse another account's queued update", async () => {
  current = { ...available, busy: true, job: downloaded };
  const view = render(
    <UpdateNotice key="member-one" authenticated settings={false} />,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "空闲时重启并更新" }),
  );
  current = { ...current, busy: false };
  view.rerender(
    <UpdateNotice key="member-two" authenticated settings={false} />,
  );
  await screen.findByRole("button", { name: "空闲时重启并更新" });
  expect(native).not.toHaveBeenCalledWith("updateInstall", expect.anything());
});
