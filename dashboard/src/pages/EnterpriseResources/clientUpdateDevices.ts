import type { ClientDeviceReport } from "../../api/modules/clientUpdates";

export type DeviceFilter = "all" | "attention" | "pending" | "latest" | "other";

const pendingPhases = new Set([
  "available",
  "downloading",
  "downloaded",
  "waiting_idle",
  "applying",
  "backing_up",
  "ready_to_swap",
  "installing",
  "starting",
  "candidate_ready",
  "rolling_back",
]);

export function latestDeviceReports(reports: readonly ClientDeviceReport[]) {
  const latest = new Map<string, ClientDeviceReport>();
  for (const report of reports) {
    const key = `${report.product || "octop-desktop"}:${report.device_id}`;
    const previous = latest.get(key);
    if (!previous || report.last_seen_at > previous.last_seen_at)
      latest.set(key, report);
  }
  return [...latest.values()].sort((a, b) => b.last_seen_at - a.last_seen_at);
}

export function deviceCategory(
  report: ClientDeviceReport,
  publishedVersion?: string,
): Exclude<DeviceFilter, "all"> {
  if (report.error_code || ["failed", "rolled_back"].includes(report.phase))
    return "attention";
  if (pendingPhases.has(report.phase)) return "pending";
  if (
    publishedVersion &&
    report.current_version === publishedVersion &&
    ["idle", "accepted"].includes(report.phase)
  )
    return "latest";
  return "other";
}

export function matchesDeviceSearch(
  report: ClientDeviceReport,
  keyword: string,
) {
  const search = keyword.trim().toLocaleLowerCase();
  return (
    !search ||
    [
      report.display_name,
      report.device_name,
      report.device_id,
      report.platform,
      report.current_version,
      report.target_version,
      report.phase,
      report.error_code,
    ].some((value) => value?.toLocaleLowerCase().includes(search))
  );
}
