import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { boardReports } from "../../api/modules/boardReports";
import ReportToSelf from "./ReportToSelf";

const member = vi.hoisted(() => ({ id: 7 }));
vi.mock("../../hooks/useCurrentUser", () => ({ useCurrentUser: () => member }));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../api/modules/boardReports", () => ({
  boardReports: { prepare: vi.fn(), finish: vi.fn(), history: vi.fn() },
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));
beforeEach(() => {
  member.id = 7;
  vi.useFakeTimers();
  vi.mocked(boardReports.history).mockResolvedValue([]);
  vi.mocked(boardReports.prepare).mockResolvedValue({
    ticket: "abc",
    at: 1,
    status: "pending",
  });
  vi.mocked(boardReports.finish).mockImplementation(async (id, send) => ({
    ticket: id,
    status: send ? "accepted" : "cancelled",
    at: 2,
  }));
});
afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});
async function click(text: string) {
  await act(async () => {
    fireEvent.click(screen.getByText("boards.report." + text));
  });
}
async function schedule() {
  const view = render(<ReportToSelf text="Example" />);
  await click("title");
  expect(boardReports.prepare).not.toHaveBeenCalled();
  await click("confirm");
  expect(boardReports.prepare).toHaveBeenCalledWith(7, "Example");
  expect(boardReports.finish).not.toHaveBeenCalled();
  return view;
}
it("holds for 30s and consumes the same ticket only once", async () => {
  const view = await schedule();
  await act(() => vi.advanceTimersByTimeAsync(29700));
  expect(boardReports.finish).not.toHaveBeenCalled();
  await act(() => vi.advanceTimersByTimeAsync(2000));
  expect(boardReports.finish).toHaveBeenCalledWith("abc", true);
  view.unmount();
  expect(boardReports.finish).toHaveBeenCalledTimes(1);
});
it("cancels the pending report when the owner switches", async () => {
  const view = await schedule();
  member.id = 8;
  view.rerender(<ReportToSelf text="Other" />);
  await act(() => vi.advanceTimersByTimeAsync(31000));
  expect(boardReports.finish).toHaveBeenCalledWith("abc", false);
  expect(boardReports.finish).toHaveBeenCalledTimes(1);
  view.unmount();
});
it("cancels rather than sending when requested", async () => {
  const view = await schedule();
  await click("cancel");
  await act(() => vi.advanceTimersByTimeAsync(32000));
  expect(boardReports.finish).toHaveBeenCalledWith("abc", false);
  expect(boardReports.finish).toHaveBeenCalledTimes(1);
  view.unmount();
});
