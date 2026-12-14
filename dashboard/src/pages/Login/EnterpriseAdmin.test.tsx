import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import EnterpriseAdmin from "./EnterpriseAdmin";
import { MemoryRouter } from "react-router-dom";
function renderAdmin(entry = "/enterprise/admin") {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <EnterpriseAdmin />
    </MemoryRouter>,
  );
}

const profile = vi.hoisted(() => ({ role: "user" }));
const viewport = vi.hoisted(() => ({ mobile: false }));
vi.mock("../../hooks/useIsMobile", () => ({
  useIsMobile: () => viewport.mobile,
}));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => profile,
}));
vi.mock("../Admin/Users", () => ({
  default: () => <div>existing-user-management</div>,
}));
vi.mock("../EnterpriseMcp/EnterpriseMcpAdmin", () => ({
  default: () => <div>company-mcp-management</div>,
}));
vi.mock("../EnterpriseResources/MemberAccessAdmin", () => ({
  default: () => <div>central-member-access</div>,
}));
vi.mock("../Feedback/ChatFaultAdmin", () => ({
  default: ({ feedbackId }: { feedbackId?: string }) => (
    <div>chat-faults-for-{feedbackId}</div>
  ),
}));
vi.mock("../EnterpriseResources/Admin", () => ({
  default: ({ resourceKind }: { resourceKind: string }) => (
    <div>company-resource-{resourceKind}</div>
  ),
}));

beforeEach(() => {
  profile.role = "user";
  viewport.mobile = false;
});

it("uses a fully named section selector on small screens", async () => {
  profile.role = "admin";
  viewport.mobile = true;
  renderAdmin("/enterprise/admin?tab=users");
  expect(
    await screen.findByText("existing-user-management"),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("combobox", { name: "enterprise.sections" }),
  ).toBeInTheDocument();
  expect(screen.queryByRole("tab", { name: "enterprise.manage" })).toBeNull();
});

it("does not offer catalog publishing to an ordinary member", async () => {
  renderAdmin();
  await screen.findByText("existing-user-management");
  expect(
    screen.queryByRole("tab", { name: "enterpriseMcp.adminTitle" }),
  ).toBeNull();
  expect(screen.queryByText("company-mcp-management")).toBeNull();
  expect(
    screen.queryByRole("tab", { name: "feedback.faultsTitle" }),
  ).toBeNull();
});

it("opens the failure records tab with the feedback link's filter", async () => {
  profile.role = "admin";
  renderAdmin("/enterprise/admin?tab=chat-faults&feedback=fb_TEST");
  expect(
    await screen.findByText("chat-faults-for-fb_TEST"),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("tab", { name: "feedback.faultsTitle" }),
  ).toHaveAttribute("aria-selected", "true");
});

it("opens unified member access by default for a super-administrator", async () => {
  profile.role = "admin";
  renderAdmin();
  expect(await screen.findByText("central-member-access")).toBeInTheDocument();
  expect(
    screen.getByRole("tab", { name: "memberAccess.title" }),
  ).toHaveAttribute("aria-selected", "true");
  fireEvent.click(screen.getByRole("tab", { name: "enterprise.manage" }));
  expect(
    await screen.findByText("existing-user-management"),
  ).toBeInTheDocument();
});

it("keeps the deployed expert and skill tabs separate", async () => {
  profile.role = "admin";
  renderAdmin();
  fireEvent.click(
    screen.getByRole("tab", { name: "enterpriseResources.expertsTitle" }),
  );
  expect(
    await screen.findByText("company-resource-expert"),
  ).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("tab", { name: "enterpriseResources.skillsTitle" }),
  );
  expect(await screen.findByText("company-resource-skill")).toBeInTheDocument();
  expect(
    screen.queryByRole("tab", { name: "enterpriseResources.title" }),
  ).toBeNull();
});

it("honors the users deep link and leaves long navigation labels intact", async () => {
  profile.role = "admin";
  renderAdmin("/enterprise/admin?tab=users");
  expect(
    await screen.findByText("existing-user-management"),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("tab", { name: "enterprise.manage" }),
  ).toHaveAttribute("aria-selected", "true");
  expect(
    screen.getByRole("tab", { name: "companyUsage.title" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "enterprise.aboutCenter" }),
  ).toBeInTheDocument();
  expect(screen.queryByText("enterprise.manageHint")).toBeNull();
});
