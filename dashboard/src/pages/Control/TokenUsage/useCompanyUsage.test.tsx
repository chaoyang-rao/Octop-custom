import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import { useCompanyUsage } from "./useCompanyUsage";
const { t } = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t }) }));
vi.mock("../../../api/request", () => ({ request: vi.fn() }));
let visibility = "visible";
beforeEach(() => {
  visibility = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(
    () => visibility as DocumentVisibilityState,
  );
  vi.mocked(request).mockResolvedValue({ rows: [], marker: "current" });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});
it("ignores obsolete responses when filters change even if the transport ignores cancellation", async () => {
  let oldResolve!: (value: unknown) => void;
  vi.mocked(request).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        oldResolve = resolve;
      }),
  );
  const { result, rerender } = renderHook(
    ({ query }) => useCompanyUsage(query),
    { initialProps: { query: "days=30" } },
  );
  rerender({ query: "days=7" });
  await waitFor(() =>
    expect(result.current.data).toMatchObject({ marker: "current" }),
  );
  await act(async () => oldResolve({ rows: [], marker: "old" }));
  expect(result.current.data).toMatchObject({ marker: "current" });
});
it("polls quietly, pauses hidden and inactive tabs, and refreshes on returning", async () => {
  vi.useFakeTimers();
  const { result, rerender } = renderHook(
    ({ active }) => useCompanyUsage("days=30", active),
    { initialProps: { active: true } },
  );
  await act(async () => {});
  expect(result.current.loading).toBe(false);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30000);
  });
  expect(request).toHaveBeenCalledTimes(2);
  expect(result.current.loading).toBe(false);
  await act(async () => {
    visibility = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(request).toHaveBeenCalledTimes(2);
  expect(result.current.paused).toBe(true);
  await act(async () => {
    visibility = "visible";
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(request).toHaveBeenCalledTimes(3);
  rerender({ active: false });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(request).toHaveBeenCalledTimes(3);
});
it("retains the last successful snapshot after refresh failure", async () => {
  const { result } = renderHook(() => useCompanyUsage("days=30"));
  await waitFor(() => expect(result.current.data).toBeDefined());
  vi.mocked(request).mockRejectedValueOnce(new Error("offline"));
  act(() => result.current.refresh());
  await waitFor(() => expect(result.current.error).toBeTruthy());
  expect(result.current.data).toMatchObject({ marker: "current" });
  expect(result.current.loading).toBe(false);
});
