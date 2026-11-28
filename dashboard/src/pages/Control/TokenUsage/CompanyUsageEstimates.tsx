import { useEffect, useState } from "react";
import { Alert, Button, Drawer, Table } from "antd";
import { useTranslation } from "react-i18next";
import {
  companyUsageApi,
  type CompanyUsageEstimate,
  type EstimateQuery,
} from "../../../api/modules/companyUsage";
import { apiErrorMessage } from "../../../utils/apiError";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

export default function CompanyUsageEstimates({
  query,
  timezone,
  onClose,
}: {
  query: EstimateQuery | null;
  timezone: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [data, setData] = useState<{
    total: number;
    rows: CompanyUsageEstimate[];
  }>({ total: 0, rows: [] });
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    setPage(1);
    setData({ total: 0, rows: [] });
  }, [query]);
  useEffect(() => {
    if (!query) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    void companyUsageApi
      .estimates(query, page, controller.signal)
      .then((next) => {
        if (!controller.signal.aborted) setData(next);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setData({ total: 0, rows: [] });
          setError(apiErrorMessage(err, t("companyUsage.loadFailed"), t));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [query, page, retry, t]);
  return (
    <Drawer
      open={!!query}
      width={860}
      title={t("companyUsage.estimateDetails")}
      onClose={onClose}
      destroyOnHidden
    >
      <Alert
        type="info"
        showIcon
        message={t("companyUsage.estimateExplanation")}
        description={t("companyUsage.estimatePrivacy")}
      />
      {query && (
        <p>
          {formatServerDateTime(query.since, timezone)} –{" "}
          {formatServerDateTime(query.until, timezone)} · {timezone}
          {query.day && ` · ${query.day}`}
        </p>
      )}
      {error && (
        <Alert
          type="error"
          role="alert"
          message={error}
          action={
            <Button onClick={() => setRetry((value) => value + 1)}>
              {t("common.refresh")}
            </Button>
          }
        />
      )}
      <Table<CompanyUsageEstimate>
        size="small"
        loading={loading}
        dataSource={data.rows}
        rowKey="request_id"
        scroll={{ x: 850 }}
        pagination={{
          current: page,
          pageSize: 10,
          total: data.total,
          showSizeChanger: false,
          onChange: setPage,
        }}
        columns={[
          {
            title: t("companyUsage.lastUsed"),
            dataIndex: "ts",
            width: 170,
            render: (value) => formatServerDateTime(value, timezone),
          },
          {
            title: t("companyUsage.member"),
            dataIndex: "member_name",
            width: 120,
          },
          { title: t("companyUsage.model"), dataIndex: "model", width: 180 },
          ...(["input_tokens", "output_tokens", "total_tokens"] as const).map(
            (key) => ({
              title: t(`companyUsage.${key}`),
              dataIndex: key,
              width: 110,
              render: (value: number) => value.toLocaleString(),
            }),
          ),
          {
            title: t("companyUsage.requestId"),
            dataIndex: "request_id",
            width: 220,
          },
        ]}
      />
    </Drawer>
  );
}
