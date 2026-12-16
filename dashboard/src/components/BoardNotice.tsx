import { App, Button } from "antd";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { boardMonitorsApi } from "../api/modules/boardMonitors";
import { useCurrentUser } from "../hooks/useCurrentUser";
import { truncatePushText } from "../utils/dashboardPushToast";
import { userCan } from "../utils/permissions";

export default function BoardNotice() {
  const { notification } = App.useApp();
  const user = useCurrentUser();
  const key =
    user && userCan(user, "connector_enabled")
      ? `board-notice:${user.id}:${user.username}`
      : null;
  const { t } = useTranslation();
  const navigate = useNavigate();
  const ui = useRef({ t, navigate });
  ui.current = { t, navigate };

  useEffect(() => {
    if (!key) return;
    let version = 0;
    let shown = "";
    let dismissed = "";

    // The socket carries only a wake-up signal. Read under the current identity
    // and ignore responses superseded by a reconnect, account switch or read.
    const refresh = async () => {
      const ticket = ++version;
      const inbox = await boardMonitorsApi.inbox().catch(() => null);
      if (!inbox || ticket !== version) return;
      const { latest, count } = inbox;
      if (!latest || !count || latest.read || latest.channel !== "app") {
        notification.destroy(key);
        shown = "";
        return;
      }
      const revision = latest.id + ":" + count;
      if (shown === revision || dismissed === latest.id) return;
      shown = revision;
      const { t } = ui.current;
      const status = latest.kind === "alert" ? "triggered" : "recovered";
      notification.open({
        key,
        type: latest.kind === "alert" ? "warning" : "success",
        duration: 0,
        closable: true,
        message: `${t("boards.monitor.events")} · ${t(
          "boards.monitor." + status,
        )} (${count})`,
        description: (
          <span style={{ overflowWrap: "anywhere", whiteSpace: "pre-line" }}>
            {truncatePushText(latest.message)}
          </span>
        ),
        onClose: () => {
          dismissed = latest.id;
        },
        actions: (
          <Button
            size="small"
            type="primary"
            onClick={() => {
              notification.destroy(key);
              ui.current.navigate("/boards", {
                state: { monitorEvents: true },
              });
            }}
          >
            {t("common.view")}
          </Button>
        ),
      });
    };
    void refresh();
    window.addEventListener("octop:board-notice", refresh);
    return () => {
      version++;
      window.removeEventListener("octop:board-notice", refresh);
      notification.destroy(key);
    };
  }, [key, notification]);
  return null;
}
