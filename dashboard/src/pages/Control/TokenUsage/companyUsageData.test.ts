import { expect, it } from "vitest";
import {
  filterCompanyRows,
  groupCompanyRows,
  usageChange,
  usageCsv,
  usageGrowth,
} from "./companyUsageData";
import type { CompanyUsageRow } from "../../../api/modules/companyUsage";
const row: CompanyUsageRow = {
  user_id: 1,
  member_name: "Alice",
  model: "a",
  requests: 1,
  input_tokens: 8,
  output_tokens: 2,
  total_tokens: 10,
  estimated_requests: 1,
  last_used: 1,
};
it("groups by stable member/model identity and computes shares after filtering", () => {
  const rows = [
    row,
    { ...row, model: "b", total_tokens: 20 },
    { ...row, user_id: 2, member_name: "Alice", total_tokens: 30 },
  ];
  const members = groupCompanyRows(rows, "member");
  expect(members).toHaveLength(2);
  expect(members.map((r) => r.share)).toEqual([50, 50]);
  expect(groupCompanyRows(rows, "model")[0]).toMatchObject({
    total_tokens: 40,
    estimated_requests: 2,
  });
  const filtered = groupCompanyRows(filterCompanyRows(rows, 1, "b"), "detail");
  expect(filtered).toHaveLength(1);
  expect(filtered[0].share).toBe(100);
  expect(
    groupCompanyRows([{ ...row, total_tokens: 0 }], "member")[0].share,
  ).toBe(0);
});
it("handles a zero baseline and labels only substantial measured growth", () => {
  expect(usageChange(10, 0)).toBe("new");
  expect(usageChange(0, 0)).toBeNull();
  expect(usageChange(0, 10)).toBe(-100);
  const now = groupCompanyRows([{ ...row, total_tokens: 10000 }], "member");
  expect(
    usageGrowth(now, [{ ...row, total_tokens: 5000 }], "member").size,
  ).toBe(1);
  expect(usageGrowth(now, [], "member").size).toBe(0);
});
it("escapes quoted CSV values and neutralizes spreadsheet formulas in labels", () => {
  const result = usageCsv([[' =HYPERLINK("bad")', "@SUM(1)", 'a,"b"\nc', 10]]);
  expect(result).toContain('"\' =HYPERLINK(""bad"")"');
  expect(result).toContain('"\'@SUM(1)"');
  expect(result).toContain('"a,""b""\nc"');
  expect(result).toContain('"10"');
  expect(result.startsWith("\ufeff")).toBe(true);
});
