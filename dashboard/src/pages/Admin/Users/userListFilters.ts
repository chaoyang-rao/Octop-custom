export interface FilterableUser {
  username: string;
  display_name?: string | null;
  email?: string | null;
  role: string;
  role_name?: string | null;
  disabled: boolean;
  login_locked?: boolean;
}
export type UserStatusFilter = "enabled" | "disabled" | "locked";

export function filterUsers<T extends FilterableUser>(
  rows: T[],
  query: string,
  role?: string,
  status?: UserStatusFilter,
): T[] {
  const needle = query.trim().toLowerCase();
  return rows.filter((row) => {
    if (role && row.role !== role) return false;
    if (status === "enabled" && row.disabled) return false;
    if (status === "disabled" && !row.disabled) return false;
    if (status === "locked" && (!row.login_locked || row.disabled))
      return false;
    return (
      !needle ||
      [row.username, row.display_name, row.email, row.role_name].some(
        (value) => value?.toLowerCase().includes(needle),
      )
    );
  });
}
