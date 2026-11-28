import { expect, it } from "vitest";
import type { ClientDeviceReport } from "../../api/modules/clientUpdates";
import {
  deviceCategory,
  latestDeviceReports,
  matchesDeviceSearch,
} from "./clientUpdateDevices";

const report: ClientDeviceReport = {
  product: "octop-desktop",
  device_id: "device-a",
  user_id: 1,
  display_name: "Member",
  device_name: "Workstation",
  platform: "windows-amd64",
  current_version: "1.0.3b3.post2026112809",
  target_version: "1.0.3b3.post2026112809",
  phase: "idle",
  error_code: null,
  last_seen_at: 100,
};

it("deduplicates by identity and product, never by display names", () => {
  const rows = latestDeviceReports([
    report,
    { ...report, last_seen_at: 105, phase: "accepted" },
    { ...report, device_id: "device-b", last_seen_at: 104 },
    { ...report, product: "octop-companion", last_seen_at: 103 },
  ]);
  expect(rows).toHaveLength(3);
  expect(rows[0].phase).toBe("accepted");
  expect(rows.map((row) => row.last_seen_at)).toEqual([105, 104, 103]);
});

it("does not claim idle or a stale accepted report is up to date without a matching active release", () => {
  expect(deviceCategory(report)).toBe("other");
  expect(deviceCategory(report, report.current_version)).toBe("latest");
  expect(deviceCategory({ ...report, phase: "accepted" }, "1.0.4")).toBe(
    "other",
  );
});

it("preserves failure and rollback signals even when the installed version matches", () => {
  expect(
    deviceCategory({ ...report, phase: "rolled_back" }, report.current_version),
  ).toBe("attention");
  expect(
    deviceCategory(
      { ...report, error_code: "CLIENT_UPDATE_INTEGRITY" },
      report.current_version,
    ),
  ).toBe("attention");
  expect(deviceCategory({ ...report, phase: "rolling_back" })).toBe("pending");
  expect(deviceCategory({ ...report, phase: "waiting_idle" })).toBe("pending");
  expect(deviceCategory({ ...report, phase: "cancelled" })).toBe("other");
});

it("searches device identity, architecture, version and raw error code without case sensitivity", () => {
  expect(matchesDeviceSearch(report, " WINDOWS ")).toBe(true);
  expect(matchesDeviceSearch(report, "device-a")).toBe(true);
  expect(
    matchesDeviceSearch({ ...report, error_code: "ERR_HASH" }, "err_hash"),
  ).toBe(true);
  expect(matchesDeviceSearch(report, "other member")).toBe(false);
});
