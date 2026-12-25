import { useEffect, useState } from "react";
import { Alert, Button, Card, Input, Select, Table, Typography } from "antd";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  feedbackApi,
  faultCodes,
  type ChatFaultRecord,
} from "../../api/modules/feedback";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import styles from "./FeedbackAdmin.module.less";

const PAGE_SIZE = 20;

export default function ChatFaultAdmin({
  feedbackId,
}: {
  feedbackId?: string;
}) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const [items, setItems] = useState<ChatFaultRecord[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState("");
  const [code, setCode] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [hasError, setHasError] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({
      q: query,
      limit: String(PAGE_SIZE),
      offset: String((page - 1) * PAGE_SIZE),
    });
    if (code) params.set("code", code);
    if (feedbackId) params.set("feedback_id", feedbackId);
    setLoading(true);
    setHasError(false);
    void feedbackApi
      .chatFaults(params, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) {
          setItems(result.items);
          setTotal(result.total);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setHasError(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [query, code, feedbackId, page, refresh]);

  return (
    <section className={styles.page} aria-label={t("feedback.faultsTitle")}>
      <Card
        title={t("feedback.faultsTitle")}
        extra={
          <Button
            loading={loading}
            onClick={() => setRefresh((value) => value + 1)}
          >
            {t("common.refresh")}
          </Button>
        }
      >
        {hasError && (
          <Alert type="error" message={t("feedback.faultsLoadFailed")} />
        )}
        {feedbackId && (
          <Typography.Paragraph>
            {t("feedback.faultsForFeedback", { id: feedbackId })}{" "}
            <Link to="?tab=chat-faults">{t("feedback.allFaults")}</Link>
          </Typography.Paragraph>
        )}
        <div className={styles.filters}>
          <Input.Search
            className={styles.search}
            aria-label={t("feedback.faultSearch")}
            placeholder={t("feedback.faultSearch")}
            maxLength={100}
            allowClear
            onSearch={(value) => {
              setQuery(value.trim());
              setPage(1);
            }}
          />
          <Select
            className={styles.section}
            allowClear
            aria-label={t("feedback.faultCode")}
            placeholder={t("feedback.faultCode")}
            options={faultCodes.map((value) => ({
              value,
              label: t(`feedback.faultCodes.${value}`),
            }))}
            onChange={(value) => {
              setCode(value ?? "");
              setPage(1);
            }}
          />
        </div>
        <Table<ChatFaultRecord>
          rowKey={(row) => [row.id, row.tool_name, row.detail_code].join(":")}
          size="small"
          loading={loading}
          dataSource={items}
          scroll={{ x: "max-content" }}
          locale={{
            emptyText: t(
              feedbackId ? "feedback.noLinkedFaults" : "feedback.noFaults",
            ),
          }}
          pagination={{
            current: page,
            total,
            pageSize: PAGE_SIZE,
            showSizeChanger: false,
            onChange: setPage,
          }}
          columns={[
            {
              title: t("feedback.diagnosisId"),
              dataIndex: "diagnosis_id",
              render: (value: string) => (
                <Typography.Text copyable>{value}</Typography.Text>
              ),
            },
            { title: t("feedback.author"), dataIndex: "author_name" },
            {
              title: t("feedback.faultStage"),
              dataIndex: "stage",
              render: (stage: string) => t(`feedback.faultStages.${stage}`),
            },
            {
              title: t("feedback.faultCode"),
              dataIndex: "code",
              render: (reason: string) => t(`feedback.faultCodes.${reason}`),
            },
            {
              title: t("feedback.faultOutcome"),
              render: (_, row) =>
                t(`feedback.faultOutcomes.${row.outcome || "unknown"}`),
            },
            {
              title: t("feedback.faultTool"),
              render: (_, row) =>
                row.tool_name ? (
                  <Typography.Text copyable>{row.tool_name}</Typography.Text>
                ) : (
                  "—"
                ),
            },
            {
              title: t("feedback.faultSummary"),
              render: (_, row) =>
                row.detail_code ? (
                  <>
                    {t(`feedback.faultDetails.${row.detail_code}`)}
                    <br />
                    <Typography.Text type="secondary">
                      {row.detail_code}
                    </Typography.Text>
                  </>
                ) : (
                  row.code
                ),
            },
            {
              title: t("feedback.elapsed"),
              dataIndex: "elapsed_ms",
              render: (elapsed: number) =>
                t("feedback.elapsedSeconds", {
                  seconds: (elapsed / 1000).toFixed(1),
                }),
            },
            {
              title: t("feedback.clientInfo"),
              render: (_, row) =>
                [row.client_platform, row.client_version]
                  .filter(Boolean)
                  .join(" · ") || "—",
            },
            {
              title: t("feedback.occurredAt"),
              dataIndex: "occurred_at",
              render: (value: number) => formatServerDateTime(value, timezone),
            },
          ]}
        />
      </Card>
    </section>
  );
}
