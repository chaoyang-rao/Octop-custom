import { Alert, Button, Space } from "antd";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { meetingKnowledgeApi } from "../api/modules/meetingKnowledge";
import { useCurrentUser } from "../hooks/useCurrentUser";

export default function MeetingTodoReminders() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const navigate = useNavigate();
  const userId = user?.id ?? null;
  const [count, setCount] = useState(0);
  const [ids, setIds] = useState<string[]>([]);

  useEffect(() => {
    setCount(0);
    setIds([]);
    if (userId == null) return;
    let cancelled = false;
    const refresh = async () => {
      const payload = await meetingKnowledgeApi
        .todoReminders()
        .catch(() => null);
      if (cancelled) return;
      if (!payload?.access || payload.items.length === 0) {
        setCount(0);
        setIds([]);
        return;
      }
      setCount(payload.items.length);
      setIds(payload.items.map((item) => item.id));
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 60_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [userId]);

  if (!count) return null;
  return (
    <Alert
      type="warning"
      showIcon
      message={t("meetingKnowledge.reminderTitle")}
      description={
        <Space wrap>
          <span>{t("meetingKnowledge.reminderBody", { count })}</span>
          <Button size="small" onClick={() => navigate("/knowledge-bases")}>
            {t("meetingKnowledge.openTodos")}
          </Button>
          <Button
            size="small"
            onClick={() =>
              void meetingKnowledgeApi.ackTodoReminders(ids).then(() => {
                setCount(0);
                setIds([]);
              })
            }
          >
            {t("meetingKnowledge.dismissReminder")}
          </Button>
        </Space>
      }
    />
  );
}
