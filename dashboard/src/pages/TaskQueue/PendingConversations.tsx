import { useState } from "react";
import { Button, Drawer, List, Tag, Alert } from "antd";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { activityApi, type Pending } from "../../api/modules/activity";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";

export default function PendingConversations() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const zone = useServerTimezone();
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Pending[]>();
  const [error, setError] = useState(false);
  async function show() {
    setOpen(true);
    setError(false);
    setItems(undefined);
    try {
      setItems(await activityApi.pending());
    } catch {
      setError(true);
    }
  }
  return (
    <>
      <Button onClick={show}>{t("runReview.pendingList")}</Button>
      <Drawer
        open={open}
        title={t("runReview.pendingList")}
        onClose={() => setOpen(false)}
        width={480}
      >
        {error ? (
          <Alert message={t("runReview.error")} type="error" />
        ) : (
          <List
            loading={!items}
            dataSource={items}
            renderItem={(r) => (
              <List.Item key={r.thread_id}>
                <List.Item.Meta
                  title={
                    <Button
                      type="link"
                      style={{
                        maxWidth: "100%",
                        height: "auto",
                        whiteSpace: "normal",
                        textAlign: "left",
                      }}
                      onClick={() =>
                        navigate(
                          "/chat/" +
                            encodeURIComponent(r.agent_id) +
                            "/" +
                            encodeURIComponent(r.thread_id),
                        )
                      }
                    >
                      {r.title || r.name}
                    </Button>
                  }
                  description={
                    <>
                      <Tag>
                        {t("runReview." + r.outcome, {
                          defaultValue: r.outcome,
                        })}
                      </Tag>
                      {r.name} · {formatServerDateTime(r.started_at, zone)}
                    </>
                  }
                />
              </List.Item>
            )}
          />
        )}
      </Drawer>
    </>
  );
}
