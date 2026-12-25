import type {
  BoardMonitor,
  DeliverySettings,
  MonitorInput,
  MonitorEvent,
  MonitorChatInput,
  MonitorProposal,
} from "../types/boardMonitors";
import { request } from "../request";

const base = "/boards/monitors";
const path = (id: string) => base + "/" + encodeURIComponent(id);
function send<T>(url: string, input?: unknown, method = "POST") {
  return request<T>(url, {
    method,
    cache: "no-store",
    body: JSON.stringify(input),
  });
}

export const boardMonitorsApi = {
  inbox: () =>
    request<{ count: number; latest: MonitorEvent | null }>(base + "/inbox", {
      cache: "no-store",
    }),
  settings: () =>
    request<DeliverySettings>(base + "/settings", { cache: "no-store" }),
  saveSettings: (body: DeliverySettings) =>
    send<DeliverySettings>(base + "/settings", body, "PUT"),
  list: () => request<BoardMonitor[]>(base, { cache: "no-store" }),
  plan: (body: MonitorChatInput, signal: AbortSignal) =>
    request<MonitorProposal>(base + "/plan", {
      method: "POST",
      body: JSON.stringify(body),
      cache: "no-store",
      signal,
    }),
  preview: (input: MonitorInput) =>
    send<{ value: number | null; error: string }>(base + "/preview", input),
  save: (input: MonitorInput, id?: string, previous?: MonitorInput) =>
    id && previous
      ? send<BoardMonitor>(path(id) + "/apply", { input, previous })
      : send<BoardMonitor>(id ? path(id) : base, input, id ? "PUT" : "POST"),
  check: (id: string) => send<BoardMonitor>(path(id) + "/check"),
  toggle: (id: string, enabled: boolean) =>
    send<BoardMonitor>(path(id) + "/toggle", { enabled }),
  read: (id: string) => send<void>(path(id) + "/read"),
  remove: (id: string) => send<void>(path(id), undefined, "DELETE"),
};
