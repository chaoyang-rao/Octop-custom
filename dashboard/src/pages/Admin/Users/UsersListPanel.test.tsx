import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import UsersListPanel from "./UsersListPanel";
import { request } from "../../../api/request";
import { applyUserRoleBatch } from "../../../api/modules/adminUsers";
vi.mock("react-pdf", () => ({
  Document: () => null,
  Page: () => null,
  pdfjs: { GlobalWorkerOptions: {} },
}));
vi.mock("../../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../../api/modules/auth", () => ({
  authApi: {
    me: vi.fn(async () => ({ id: 1, role: "admin" })),
    adminResetMfa: vi.fn(),
  },
}));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useSetCurrentUser: () => stableUi.setCurrentUser,
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../../hooks/useCardTableView", () => ({
  useCardTableView: () => ({
    viewMode: "table",
    showCardView: false,
    setViewMode: vi.fn(),
  }),
}));
vi.mock("../../../api/modules/userRoles", async (original) => ({
  ...(await original<typeof import("../../../api/modules/userRoles")>()),
  userRolesApi: {
    list: vi.fn(async () => [
      {
        user_role_id: "admin",
        user_role_name: "Admin",
        system_role: "admin",
        permissions: [],
      },
      {
        user_role_id: "user",
        user_role_name: "Member",
        system_role: "user",
        permissions: ["nav.chat"],
      },
    ]),
  },
}));
vi.mock("../../../api/modules/adminUsers", () => ({
  applyUserRoleBatch: vi.fn(),
}));
vi.mock("../../Experts/components/EditAgentDrawer", () => ({
  default: () => null,
}));
vi.mock("./InviteDrawer", () => ({ default: () => null }));
vi.mock("../../Experts/components/AgentCard", () => ({
  AgentCard: ({ agent }: { agent: { name: string } }) => (
    <div>{agent.name}</div>
  ),
}));
const stableUi = vi.hoisted(() => ({
  setCurrentUser: vi.fn(),
  t: (key: string) => key,
  i18n: { language: "zh" },
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: stableUi.t, i18n: stableUi.i18n }),
}));
const rows = [
  {
    id: 1,
    username: "alice",
    display_name: "Alice",
    role: "admin",
    role_name: "Admin",
    disabled: false,
    created_at: 1795597200,
  },
  {
    id: 2,
    username: "bob",
    display_name: "Bob",
    role: "user",
    role_name: "Member",
    disabled: false,
    created_at: 1795597200,
  },
  {
    id: 3,
    username: "carol",
    display_name: "Carol",
    role: "user",
    role_name: "Member",
    disabled: true,
    created_at: 1795597200,
  },
];
beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  vi.mocked(request).mockImplementation(async (path) => {
    if (path === "/users") return rows;
    if (path === "/users/permissions") return [];
    if (path === "/agents") return [];
    throw new Error("Unexpected request " + path);
  });
});
async function open() {
  render(<UsersListPanel identityOnly />);
  await screen.findByText("Alice");
}
function userRow(name: string) {
  return screen.getByRole("row", { name: new RegExp(name) });
}

it("places enabled, creation and lock fields before email and quiets zero expert counts", async () => {
  await open();
  const headers = screen
    .getAllByRole("columnheader")
    .map((element) => element.textContent);
  expect(headers.indexOf("common.enabled")).toBeLessThan(
    headers.indexOf("adminUsers.colEmail"),
  );
  expect(headers.indexOf("adminUsers.colCreatedAt")).toBeLessThan(
    headers.indexOf("adminUsers.colEmail"),
  );
  expect(headers.indexOf("adminUsers.colLoginLock")).toBeLessThan(
    headers.indexOf("adminUsers.colEmail"),
  );
  expect(
    screen.getByRole("combobox", { name: "adminUsers.roleFilter" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("combobox", { name: "adminUsers.statusFilter" }),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "adminUsers.viewUserExperts" }),
  ).toBeNull();
});

it("opens the associated expert list from a nonzero count", async () => {
  const previous = vi.mocked(request).getMockImplementation()!;
  vi.mocked(request).mockImplementation(async (path, options) =>
    path === "/agents?scope=all"
      ? [
          {
            id: 11,
            agent_id: "demo-expert",
            user_id: 2,
            name: "Demo expert",
            state: "stopped",
          },
        ]
      : previous(path, options),
  );
  render(<UsersListPanel />);
  const counter = await screen.findByRole("button", {
    name: "adminUsers.viewUserExperts",
  });
  expect(counter).toHaveTextContent("1");
  fireEvent.click(counter);
  expect(await screen.findByText("Demo expert")).toBeInTheDocument();
});
it("dismisses the explanation and filters without writing any account", async () => {
  await open();
  fireEvent.click(screen.getByRole("button", { name: /close/i }));
  expect(screen.queryByText("adminUsers.roleLegendTitle")).toBeNull();
  fireEvent.change(
    screen.getByRole("textbox", { name: "adminUsers.searchPlaceholder" }),
    { target: { value: "bob" } },
  );
  expect(screen.getByText("Bob")).toBeInTheDocument();
  expect(screen.queryByText("Alice")).toBeNull();
  expect(
    vi.mocked(request).mock.calls.every(([, options]) => !options?.method),
  ).toBe(true);
});
it("shows the selection toolbar and clears selection explicitly", async () => {
  await open();
  fireEvent.click(within(userRow("Bob")).getByRole("checkbox"));
  const toolbar = screen.getByRole("toolbar", {
    name: "adminUsers.batchToolbar",
  });
  expect(
    within(toolbar).getByRole("button", { name: "adminUsers.batchSetRole" }),
  ).toBeInTheDocument();
  fireEvent.click(
    within(toolbar).getByRole("button", { name: "adminUsers.batchClear" }),
  );
  expect(
    screen.queryByRole("toolbar", { name: "adminUsers.batchToolbar" }),
  ).toBeNull();
});
it("hides security operations in a labeled menu and prevents deleting yourself", async () => {
  await open();
  const row = userRow("Alice");
  expect(
    within(row).getByRole("button", { name: "common.edit" }),
  ).toBeInTheDocument();
  expect(
    within(row).queryByRole("button", { name: "adminUsers.resetPassword" }),
  ).toBeNull();
  fireEvent.click(
    within(row).getByRole("button", { name: "adminUsers.moreActions" }),
  );
  expect(
    await screen.findByRole("menuitem", { name: "adminUsers.resetPassword" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("menuitem", { name: "common.delete" }),
  ).toHaveAttribute("aria-disabled", "true");
});
it("keeps failed users selected after applying a role to a batch", async () => {
  vi.mocked(applyUserRoleBatch).mockResolvedValue({
    action: "set_role",
    results: [
      { user_id: 2, ok: true },
      { user_id: 3, ok: false, code: "FORBIDDEN" },
    ],
    succeeded: 1,
    failed: 1,
  });
  await open();
  fireEvent.click(within(userRow("Bob")).getByRole("checkbox"));
  fireEvent.click(within(userRow("Carol")).getByRole("checkbox"));
  fireEvent.click(
    screen.getByRole("button", { name: "adminUsers.batchSetRole" }),
  );
  const modal = screen.getByRole("dialog");
  fireEvent.mouseDown(within(modal).getByRole("combobox"));
  fireEvent.click(
    await screen.findByText("Member", {
      selector: ".ant-select-item-option-content",
    }),
  );
  fireEvent.click(
    within(modal).getByRole("button", { name: "adminUsers.batchApplyRole" }),
  );
  await waitFor(() =>
    expect(applyUserRoleBatch).toHaveBeenCalledWith(
      [2, 3],
      expect.objectContaining({ user_role_id: "user" }),
      expect.any(AbortSignal),
    ),
  );
  await waitFor(() =>
    expect(within(userRow("Carol")).getByRole("checkbox")).toBeChecked(),
  );
  expect(within(userRow("Bob")).getByRole("checkbox")).not.toBeChecked();
}, 10000);
