import { beforeEach, expect, it, vi } from "vitest";
import { request } from "../request";
import { applyUserRoleBatch } from "./adminUsers";
import type { UserRole } from "./userRoles";
vi.mock("../request", () => ({ request: vi.fn() }));
beforeEach(() => vi.clearAllMocks());
const role = {
  user_role_id: "analyst",
  system_role: "user",
  permissions: ["nav.chat"],
} as UserRole;

it("uses existing per-user checks, sends explicit permissions, deduplicates and retains partial failures", async () => {
  vi.mocked(request)
    .mockResolvedValueOnce({})
    .mockRejectedValueOnce(
      new Error(
        '{"error":{"code":"FORBIDDEN","message":"cannot demote yourself"}}',
      ),
    )
    .mockResolvedValueOnce({});
  const result = await applyUserRoleBatch([2, 1, 2, 3], role);
  expect(vi.mocked(request).mock.calls.map(([path]) => path)).toEqual([
    "/users/2",
    "/users/1",
    "/users/3",
  ]);
  expect(
    JSON.parse(vi.mocked(request).mock.calls[0][1]!.body as string),
  ).toEqual({ role: "analyst", permissions: ["nav.chat"] });
  expect(result.succeeded).toBe(2);
  expect(result.failed).toBe(1);
  expect(result.results[1]).toMatchObject({
    user_id: 1,
    ok: false,
    code: "FORBIDDEN",
  });
});
it("applies the administrator template without carrying member permission overrides", async () => {
  vi.mocked(request).mockResolvedValue({});
  await applyUserRoleBatch([2], {
    ...role,
    user_role_id: "admin",
    system_role: "admin",
  });
  expect(
    JSON.parse(vi.mocked(request).mock.calls[0][1]!.body as string),
  ).toEqual({ role: "admin", permissions: [] });
});

it("stops unissued role requests when the owning page is left", async () => {
  const controller = new AbortController();
  vi.mocked(request).mockImplementationOnce(async () => {
    controller.abort();
    return {};
  });
  const result = await applyUserRoleBatch([2, 3, 4], role, controller.signal);
  expect(request).toHaveBeenCalledTimes(1);
  expect(result).toMatchObject({ succeeded: 1, failed: 2 });
});

it("does not repeat a transport failure for the rest of the selection", async () => {
  vi.mocked(request).mockRejectedValueOnce(new TypeError("Failed to fetch"));
  const result = await applyUserRoleBatch([2, 3], role);
  expect(request).toHaveBeenCalledTimes(1);
  expect(result).toMatchObject({ succeeded: 0, failed: 2 });
});
