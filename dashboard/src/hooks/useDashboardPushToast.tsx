import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { buildDashboardNotifyWsUrl } from "../api/modules/wsNotifications";
import { getAuthToken } from "../api/request";
import { useAgent } from "../context/AgentContext";
import DashboardPushShelf, {
  type ExpertNotice,
} from "../components/DashboardPushShelf";
import {
  emitSessionEvent,
  invalidateHistory,
} from "../pages/Chat/hooks/chatStore";
import {
  parseDashboardPushFrame,
  truncatePushText,
} from "../utils/dashboardPushToast";
const PING_INTERVAL_MS = 25_000;
const MAX_RETRY_MS = 15_000;

/** Keep expert pushes in a collapsed notification shelf. */
export function useDashboardPushToast(): ReactNode {
  const [notices, setNotices] = useState<ExpertNotice[]>([]);
  const navigate = useNavigate();
  const { t } = useTranslation();
  const { refresh, agents } = useAgent();
  const agentsRef = useRef(agents);
  agentsRef.current = agents;
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const tRef = useRef(t);
  tRef.current = t;
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;

  useEffect(() => {
    let ws: WebSocket | null = null;
    let closed = false;
    let retry = 0;
    let reconnectTimer: number | null = null;

    const clearReconnect = () => {
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
    };

    const scheduleReconnect = () => {
      if (closed) return;
      clearReconnect();
      const delay = Math.min(1000 * 2 ** retry, MAX_RETRY_MS);
      retry += 1;
      reconnectTimer = window.setTimeout(connect, delay);
    };

    const connect = () => {
      if (closed) return;
      const token = getAuthToken();
      if (!token) {
        scheduleReconnect();
        return;
      }
      let socket: WebSocket;
      try {
        socket = new WebSocket(buildDashboardNotifyWsUrl());
      } catch {
        scheduleReconnect();
        return;
      }
      if (ws && ws !== socket) {
        const prev = ws;
        ws = null;
        try {
          prev.close();
        } catch {
          // ignore
        }
      }
      ws = socket;
      socket.onopen = () => {
        if (closed || ws !== socket) return;
        retry = 0;
        window.dispatchEvent(new Event("octop:board-notice"));
      };
      socket.onmessage = (event) => {
        if (closed || ws !== socket) return;
        let raw: unknown;
        try {
          raw = JSON.parse(String(event.data));
        } catch {
          return;
        }
        if (raw && typeof raw === "object" && "type" in raw) {
          if (raw.type === "pong") return;
          if (raw.type === "board_notice") {
            window.dispatchEvent(new Event("octop:board-notice"));
            return;
          }
        }
        const parsed = parseDashboardPushFrame(raw);
        if (!parsed) return;
        void refreshRef.current({ silent: true });
        // A proactive run wrote to this thread outside the chat socket. Stale it
        // here (not in the chat page listener) so the cached page is dropped
        // even when the push lands while another route is open.
        invalidateHistory(parsed.thread_id);
        // Refresh the sidebar and the open thread's history without a reload.
        emitSessionEvent({
          kind: "sessionsChanged",
          sessionId: parsed.thread_id,
          agentId: parsed.agent_id,
        });
        if (parsed.toast === false) return;
        const agent = agentsRef.current.find(
          (a) => a.agent_id === parsed.agent_id,
        );
        const id = `dash-push-${parsed.agent_id}-${parsed.thread_id}`;
        setNotices((previous) =>
          [
            {
              id,
              agentId: parsed.agent_id,
              threadId: parsed.thread_id,
              name:
                parsed.agent_name ||
                agent?.name ||
                tRef.current("chat.pushToast.titleFallback"),
              text: truncatePushText(parsed.text),
              count:
                (previous.find((notice) => notice.id === id)?.count || 0) + 1,
              color: agent?.color?.trim(),
              iconUrl: agent?.icon_url,
              iconName: agent?.icon_name,
            },
            ...previous.filter((notice) => notice.id !== id),
          ].slice(0, 30),
        );
      };
      socket.onclose = () => {
        if (ws !== socket) return;
        ws = null;
        if (!closed) scheduleReconnect();
      };
    };

    connect();
    const pingTimer = window.setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          // ignore
        }
      }
    }, PING_INTERVAL_MS);

    return () => {
      closed = true;
      clearReconnect();
      window.clearInterval(pingTimer);
      if (ws) {
        try {
          ws.close();
        } catch {
          // ignore
        }
      }
    };
  }, []);
  return (
    <DashboardPushShelf
      notices={notices}
      onOpen={(notice) => {
        setNotices((previous) =>
          previous.filter((item) => item.id !== notice.id),
        );
        navigateRef.current(
          `/chat/${encodeURIComponent(notice.agentId)}/${encodeURIComponent(
            notice.threadId,
          )}`,
        );
      }}
      onDismiss={(id) =>
        setNotices((previous) => previous.filter((notice) => notice.id !== id))
      }
      onClear={() => setNotices([])}
    />
  );
}
