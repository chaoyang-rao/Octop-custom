import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { request } from "../../../api/request";
import { saveBlobAsFile } from "../../../utils/saveBlobAsFile";
import CompanyModelUsage from "./CompanyModelUsage";
import type { CompanyUsageSummary } from "../../../api/modules/companyUsage";

const { t } = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t }) }));
vi.mock("../../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../../utils/saveBlobAsFile", () => ({
  saveBlobAsFile: vi.fn().mockResolvedValue(undefined),
}));
vi.mock("./CompanyUsageTrend", () => ({
  default: ({ onDay }: { onDay: (day: string) => void }) => (
    <button onClick={() => onDay("2026-11-20")}>inspect-day</button>
  ),
}));
const row = {
  user_id: 7,
  member_name: "Alice",
  model: "company-model",
  requests: 2,
  input_tokens: 12,
  output_tokens: 3,
  total_tokens: 15,
  estimated_requests: 1,
  last_used: 1795219200,
};
function summary(): CompanyUsageSummary {
  return {
    scope: "company",
    timezone: "Asia/Shanghai",
    utc_offset: "UTC+08:00",
    range_start: 1795180800,
    range_end: 1795267200,
    previous_start: 1795094400,
    previous_end: 1795180800,
    generated_at: 1795267200,
    rows: [row],
    previous_rows: [],
    daily: [
      {
        ...row,
        day: "2026-11-20",
        period: "current",
        range_start: 1795180800,
        range_end: 1795267200,
      },
    ],
    previous_daily: [],
    calendar: ["2026-11-20"],
    day_windows: [
      {
        day: "2026-11-20",
        range_start: 1795180800,
        range_end: 1795267200,
        previous_start: 1795094400,
        previous_end: 1795180800,
      },
    ],
    quotas: [],
    can_manage_members: true,
    management_url: "/enterprise/admin?tab=users&usersTab=local",
  };
}
let current = summary();
let restoreVisibility: () => void;
beforeEach(() => {
  current = summary();
  const visibility = vi
    .spyOn(document, "visibilityState", "get")
    .mockReturnValue("visible");
  restoreVisibility = () => visibility.mockRestore();
  vi.mocked(request).mockImplementation(async (path) =>
    path.includes("/estimates?")
      ? {
          total: 1,
          rows: [
            {
              ...row,
              request_id: "trace-test",
              ts: row.last_used,
              source: "dora_model_estimate",
            },
          ],
        }
      : current,
  );
});
afterEach(() => {
  cleanup();
  restoreVisibility();
  vi.clearAllMocks();
});
function renderPage() {
  return render(
    <MemoryRouter>
      <CompanyModelUsage />
    </MemoryRouter>,
  );
}

it("uses server scope and timezone and opens scoped estimate metadata", async () => {
  renderPage();
  expect(await screen.findByText("Alice")).toBeInTheDocument();
  expect(
    screen.getByText(/companyUsage.company · Asia\/Shanghai \(UTC\+08:00\)/),
  ).toBeInTheDocument();
  expect(request).toHaveBeenCalledWith(
    "/enterprise/models/usage?days=30",
    expect.objectContaining({ signal: expect.any(AbortSignal) }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "companyUsage.estimated" }),
  );
  expect(await screen.findByText("trace-test")).toBeInTheDocument();
  const detailCall = vi
    .mocked(request)
    .mock.calls.find(([url]) => url.includes("/estimates?"))![0];
  expect(detailCall).toContain("member_id=7");
  expect(detailCall).toContain("model=company-model");
  expect(detailCall).toContain("since=1795180800");
});
it("groups models by member without losing counts and resets pagination on a member filter", async () => {
  current.rows = Array.from({ length: 42 }, (_, index) => ({
    ...row,
    user_id: index < 21 ? 7 : 8,
    member_name: index < 21 ? "Alice" : "Bob",
    model: `model-${String(index % 21).padStart(2, "0")}`,
    total_tokens: 1000 - index,
  }));
  renderPage();
  await screen.findAllByText("Alice");
  fireEvent.click(screen.getByTitle("2"));
  expect(screen.queryByText("model-00")).toBeInTheDocument(); // Bob's first model is on this page.
  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: "companyUsage.member" }),
  );
  fireEvent.click(
    await screen.findByText("Alice", {
      selector: ".ant-select-item-option-content",
    }),
  );
  await waitFor(() => expect(screen.queryByText("model-20")).toBeNull());
  expect(screen.getByText("model-00")).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("radio", { name: "companyUsage.views.member" }),
  );
  expect(within(screen.getByRole("table")).queryByText("model-00")).toBeNull();
  expect(within(screen.getByRole("table")).getByText("42")).toBeInTheDocument();
});
it("offers personal scope only as reported by the center", async () => {
  current.scope = "self";
  current.rows = [];
  current.can_manage_members = false;
  renderPage();
  expect(await screen.findByText(/companyUsage.self ·/)).toBeInTheDocument();
  expect(screen.queryByText(/companyUsage.company ·/)).toBeNull();
});

it("does not invent a zero baseline when a legacy response omits previous-period data", async () => {
  delete (current as Partial<CompanyUsageSummary>).previous_rows;
  renderPage();
  await screen.findByText("Alice");
  expect(
    screen.getAllByText(/companyUsage.comparisonUnavailable/),
  ).toHaveLength(4);
  expect(screen.queryByText(/companyUsage.newUsage/)).toBeNull();
});
it("exports all current-view rows with reconciliation and estimate fields", async () => {
  renderPage();
  await screen.findByText("Alice");
  fireEvent.click(
    screen.getByRole("radio", { name: "companyUsage.views.member" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "companyUsage.export" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "CSV" }));
  await waitFor(() => expect(saveBlobAsFile).toHaveBeenCalledOnce());
  const [blob, name] = vi.mocked(saveBlobAsFile).mock.calls[0];
  expect(name).toContain("company-usage-member-");
  expect(blob.type).toContain("text/csv");
  const text = await new Promise<string>((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
  expect(text).toContain("range_end_exclusive");
  expect(text).toContain("estimated_requests");
  expect(text).toContain("Asia/Shanghai");
  expect(text).toContain("companyUsage.estimateExplanation");
});
it("shows lifetime quota alerts independently from zero period usage and links to member management", async () => {
  current.rows = [];
  current.quotas = [{ user_id: 7, member_name: "Alice", used: 90, quota: 100 }];
  renderPage();
  expect(
    await screen.findByText("companyUsage.quotaWarning"),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("link", { name: "companyUsage.manageQuota" }),
  ).toHaveAttribute(
    "href",
    "/enterprise/admin?tab=users&usersTab=local&userSearch=Alice",
  );
});

it("drills a growing model into its members and offers the trusted quota shortcut without a configured quota", async () => {
  current.rows = [{ ...row, total_tokens: 20000 }];
  current.previous_rows = [{ ...row, total_tokens: 10000 }];
  renderPage();
  await screen.findByText("Alice");
  fireEvent.click(
    screen.getByRole("radio", { name: "companyUsage.views.model" }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "companyUsage.growthMembers" }),
  );
  expect(
    screen.getByRole("radio", { name: "companyUsage.views.member" }),
  ).toBeChecked();
  expect(
    within(screen.getByRole("table")).getByRole("link", { name: "Alice" }),
  ).toHaveAttribute(
    "href",
    "/enterprise/admin?tab=users&usersTab=local&userSearch=Alice",
  );
});

it("exports every filtered row across pages and writes untrusted XLSX labels as text", async () => {
  current.rows = Array.from({ length: 25 }, (_, index) => ({
    ...row,
    member_name: "=1+1",
    model: `model-${index}`,
    estimated_requests: 0,
  }));
  renderPage();
  await screen.findAllByText("=1+1");
  fireEvent.click(screen.getByRole("button", { name: "companyUsage.export" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "CSV" }));
  await waitFor(() => expect(saveBlobAsFile).toHaveBeenCalledTimes(1));
  const text = await new Promise<string>((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(vi.mocked(saveBlobAsFile).mock.calls[0][0]);
  });
  expect(text.split("\r\n")).toHaveLength(26);
  expect(text).toContain("'=1+1");
  fireEvent.click(screen.getByRole("button", { name: "companyUsage.export" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "XLSX" }));
  await waitFor(() => expect(saveBlobAsFile).toHaveBeenCalledTimes(2));
  const bytes = await new Promise<ArrayBuffer>((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.readAsArrayBuffer(vi.mocked(saveBlobAsFile).mock.calls[1][0]);
  });
  const xlsx = await import("xlsx");
  const sheet = xlsx.read(bytes, { type: "array" }).Sheets.Usage;
  expect(xlsx.utils.sheet_to_json(sheet)).toHaveLength(25);
  expect(sheet.I2).toMatchObject({ t: "s", v: "=1+1" });
  expect(sheet.I2.f).toBeUndefined();
});
