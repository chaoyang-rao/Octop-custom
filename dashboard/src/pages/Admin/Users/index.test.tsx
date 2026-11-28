import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import UsersPage from ".";
const profile = vi.hoisted(() => ({
  id: 1,
  role: "admin",
  permissions: [] as string[],
}));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => profile,
}));
vi.mock("./UsersListPanel", () => ({ default: () => <div>users-list</div> }));
vi.mock("./RolesPanel", () => ({ default: () => <div>roles-list</div> }));
vi.mock("./GroupsPanel", () => ({ default: () => null }));
vi.mock("./SsoPanel", () => ({ default: () => <div>oidc-settings</div> }));
vi.mock("./LdapPanel", () => ({ default: () => <div>ldap-settings</div> }));
vi.mock("./OauthProviderCard", () => ({
  default: () => <div>oauth-settings</div>,
}));
vi.mock("../../../layouts/PageShell", () => ({
  default: {
    Tabbed: ({
      tabBar,
      children,
    }: {
      tabBar: React.ReactNode;
      children: React.ReactNode;
    }) => (
      <section data-testid="page-shell">
        {tabBar}
        {children}
      </section>
    ),
  },
}));
function QueryProbe() {
  const [params] = useSearchParams();
  return <output data-testid="query">{params.toString()}</output>;
}
function open(entry: string, identityOnly = true) {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <UsersPage identityOnly={identityOnly} />
      <QueryProbe />
    </MemoryRouter>,
  );
}
beforeEach(() => {
  profile.role = "admin";
  profile.permissions = [];
});

it("groups login providers and keeps nested navigation separate from the enterprise tab", async () => {
  open("/enterprise/admin?tab=users&usersTab=ldap");
  expect(await screen.findByText("ldap-settings")).toBeInTheDocument();
  expect(screen.getAllByRole("tab")).toHaveLength(4);
  expect(
    screen.getByRole("tab", { name: "adminUsers.loginSettings" }),
  ).toHaveAttribute("aria-selected", "true");
  expect(
    screen.getByRole("combobox", { name: "adminUsers.loginProvider" }),
  ).toBeInTheDocument();
  expect(screen.queryByTestId("page-shell")).toBeNull();
  fireEvent.click(screen.getByRole("tab", { name: "adminUsers.tabLocal" }));
  await screen.findByText("users-list");
  expect(screen.getByTestId("query")).toHaveTextContent("tab=users");
  expect(screen.getByTestId("query")).not.toHaveTextContent("usersTab=");
});
it("preserves legacy provider bookmarks", async () => {
  open("/enterprise/admin?tab=ldap");
  await screen.findByText("ldap-settings");
  await waitFor(() =>
    expect(screen.getByTestId("query")).toHaveTextContent(
      "tab=users&usersTab=ldap",
    ),
  );
});
it("retains the standalone page and its original tab query", async () => {
  open("/admin/users?tab=roles", false);
  expect(await screen.findByText("roles-list")).toBeInTheDocument();
  expect(screen.getByTestId("page-shell")).toBeInTheDocument();
  expect(screen.getByTestId("query")).toHaveTextContent("tab=roles");
});
it("does not make a disallowed login provider available through the new group", async () => {
  profile.role = "user";
  profile.permissions = ["sso_ldap"];
  open("/enterprise/admin?tab=users&usersTab=feishu");
  expect(screen.queryByText("oauth-settings")).toBeNull();
  expect(
    screen.queryByRole("combobox", { name: "adminUsers.loginProvider" }),
  ).toBeNull();
});
