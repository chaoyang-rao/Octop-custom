import { request } from "../request";
import type { UserRole } from "./userRoles";
import { parseApiError } from "../../utils/apiError";

export type UserBatchAction =
  | "enable"
  | "disable"
  | "delete"
  | "set_token_quota"
  | "set_max_agents"
  | "set_role";
export interface UserBatchResponse {
  action: UserBatchAction;
  results: {
    user_id: number;
    ok: boolean;
    error?: string | null;
    code?: string | null;
  }[];
  succeeded: number;
  failed: number;
}

/** Use the existing per-user authorization and role-template policy checks. */
export async function applyUserRoleBatch(
  ids: readonly number[],
  role: UserRole,
  signal?: AbortSignal,
): Promise<UserBatchResponse> {
  const results: UserBatchResponse["results"] = [];
  const uniqueIds = [...new Set(ids)];
  for (const id of uniqueIds) {
    if (signal?.aborted) break;
    try {
      await request(`/users/${id}`, {
        method: "PATCH",
        signal,
        body: JSON.stringify({
          role: role.user_role_id,
          // Explicit permissions also invoke the server's delegation and
          // last-user-manager checks, exactly as the single-user form does.
          permissions: role.system_role === "admin" ? [] : role.permissions,
        }),
      });
      results.push({ user_id: id, ok: true });
    } catch (error) {
      const parsed = parseApiError(error);
      results.push({
        user_id: id,
        ok: false,
        code: parsed?.code,
        error: parsed?.message,
      });
      // Stop after a transport failure or cancellation instead of repeating
      // unavailable requests for the rest of a potentially large selection.
      if (!parsed || signal?.aborted) break;
    }
  }
  for (const id of uniqueIds.slice(results.length))
    results.push({ user_id: id, ok: false });
  const succeeded = results.filter((result) => result.ok).length;
  return {
    action: "set_role",
    results,
    succeeded,
    failed: results.length - succeeded,
  };
}
