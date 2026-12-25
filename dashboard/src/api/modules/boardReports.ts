import { request } from "../request";

export type Receipt = {
  ticket: string;
  at: number;
  status: "pending" | "accepted" | "unknown" | "expired" | "cancelled";
};
const path = "/boards/reports";
export const boardReports = {
  history: () => request<Receipt[]>(path, { cache: "no-store" }),
  prepare: (owner: number, text: string) =>
    request<Receipt>(path, {
      method: "POST",
      body: JSON.stringify({ owner, text }),
    }),
  finish: (ticket: string, send: boolean) =>
    request<Receipt>(
      path + "/" + encodeURIComponent(ticket) + (send ? "/send" : "/cancel"),
      { method: "POST" },
    ),
};
