import { useState } from "react";
import {
  Button,
  Modal,
  Table,
  Space,
  Typography,
  InputNumber,
  Select,
  Alert,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  activityApi,
  type Analysis,
  type CostLine,
} from "../../../api/modules/activity";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

type Rates = { input?: number; output?: number; cache?: number };
export function estimate(row: CostLine, rate?: Rates) {
  if (rate?.input == null || rate.output == null) return undefined;
  const cached = Math.min(row.input_tokens, row.cache_read_tokens);
  return (
    ((row.input_tokens - cached) * rate.input +
      cached * (rate.cache ?? rate.input) +
      row.output_tokens * rate.output) /
    1_000_000
  );
}
export default function UsageAnalysis({
  range,
  uid,
  agent,
}: {
  range: string;
  uid: number | "all" | null;
  agent: string;
}) {
  const { t } = useTranslation();
  const zone = useServerTimezone();
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<Analysis>();
  const [error, setError] = useState(false);
  const [model, setModel] = useState<string>();
  const [rates, setRates] = useState<Record<string, Rates>>({});
  const [group, setGroup] = useState<
    "thread_id" | "task_id" | "agent_id" | "source"
  >("thread_id");
  const lines = (data?.usage ?? []).filter(
    (row) => agent === "all" || row.agent_id === agent,
  );
  const signals = (data?.signals ?? []).filter(
    (row) => agent === "all" || row.agent_id === agent,
  );
  const models = Array.from(new Set(lines.map((row) => row.model)));
  const selected = model ?? models[0];
  const buckets = new Map<
    string,
    {
      key: string;
      name: string;
      model: string;
      calls: number;
      tokens: number;
      amount: number | undefined;
    }
  >();
  for (const row of lines) {
    const raw = row[group];
    const name =
      group === "thread_id"
        ? row.title || raw
        : group === "agent_id"
        ? row.expert || raw
        : group === "source"
        ? t("runReview." + raw, { defaultValue: raw })
        : raw;
    const key = JSON.stringify([raw, row.model]);
    const prev = buckets.get(key) ?? {
      key,
      name: name || "—",
      model: row.model,
      calls: 0,
      tokens: 0,
      amount: 0,
    };
    const cost = estimate(row, rates[row.model]);
    prev.calls += row.model_calls;
    prev.tokens += row.total_tokens;
    prev.amount =
      prev.amount == null || cost == null ? undefined : prev.amount + cost;
    buckets.set(key, prev);
  }
  async function show() {
    setOpen(true);
    setData(undefined);
    setError(false);
    if (uid === "all") return;
    try {
      setData(await activityApi.usage(range, uid ?? undefined));
    } catch {
      setError(true);
    }
  }
  const title = t("runReview.usage");
  const names = {
    thread_id: t("runReview.session"),
    task_id: t("runReview.task"),
    agent_id: t("runReview.expert"),
    source: t("runReview.source"),
  };
  return (
    <>
      <Button onClick={show}>{title}</Button>
      <Modal
        width={1040}
        open={open}
        title={title}
        onCancel={() => setOpen(false)}
        footer={null}
      >
        {uid === "all" ? (
          <Alert message={t("runReview.chooseUser")} type="info" />
        ) : error ? (
          <Alert message={t("runReview.error")} type="error" />
        ) : (
          <Space direction="vertical" style={{ width: "100%" }} size="middle">
            <Typography.Text type="secondary">
              {t("runReview.analysisHint")}
            </Typography.Text>
            <Space wrap>
              <Select
                style={{ minWidth: 140 }}
                value={group}
                onChange={setGroup}
                options={Object.entries(names).map(([value, label]) => ({
                  value,
                  label,
                }))}
              />
              <strong>
                {lines.reduce((n, r) => n + r.total_tokens, 0).toLocaleString()}{" "}
                Token
              </strong>
            </Space>
            {models.length > 0 && (
              <details>
                <summary>{t("runReview.price")}</summary>
                <p>{t("runReview.priceHint")}</p>
                <Space wrap>
                  <Select
                    value={selected}
                    style={{ minWidth: 160 }}
                    onChange={setModel}
                    options={models.map((value) => ({
                      value,
                      label: value || "—",
                    }))}
                  />
                  {(["input", "output", "cache"] as const).map((k) => (
                    <label key={k}>
                      {t("runReview." + k)}{" "}
                      <InputNumber
                        min={0}
                        max={1e9}
                        value={rates[selected]?.[k] ?? null}
                        onChange={(v) =>
                          setRates((r) => ({
                            ...r,
                            [selected]: { ...r[selected], [k]: v ?? undefined },
                          }))
                        }
                      />
                    </label>
                  ))}
                </Space>
              </details>
            )}
            <Table
              size="small"
              loading={!data}
              pagination={{ pageSize: 8 }}
              scroll={{ x: 680 }}
              dataSource={[...buckets.values()].sort(
                (a, b) => b.tokens - a.tokens,
              )}
              columns={[
                { title: names[group], dataIndex: "name", ellipsis: true },
                {
                  title: t("runReview.model"),
                  dataIndex: "model",
                  ellipsis: true,
                },
                {
                  title: t("runReview.callsCount"),
                  dataIndex: "calls",
                  width: 112,
                },
                {
                  title: "Token",
                  dataIndex: "tokens",
                  width: 125,
                  render: (n) => n.toLocaleString(),
                },
                {
                  title: t("runReview.amount"),
                  dataIndex: "amount",
                  width: 132,
                  render: (n) => (n == null ? "—" : n.toFixed(6)),
                },
              ]}
            />
            <b>{t("runReview.signals")}</b>
            <Typography.Text type="secondary">
              {t("runReview.signalsHint")}
            </Typography.Text>
            <Table
              size="small"
              rowKey={(r) => r.thread_id + "-" + r.started_at + "-" + r.run_id}
              pagination={{ pageSize: 6 }}
              scroll={{ x: 800 }}
              dataSource={signals}
              columns={[
                {
                  title: t("runReview.when"),
                  dataIndex: "started_at",
                  render: (n) => formatServerDateTime(n, zone),
                  width: 175,
                },
                {
                  title: t("runReview.session"),
                  dataIndex: "thread_id",
                  ellipsis: true,
                  render: (id) =>
                    lines.find((l) => l.thread_id === id)?.title || id,
                },
                {
                  title: t("runReview.activity"),
                  dataIndex: "outcome",
                  render: (v) => t("runReview." + v, { defaultValue: v }),
                },
                { title: t("runReview.input"), dataIndex: "input_tokens" },
                { title: t("runReview.countRetry"), dataIndex: "retry_count" },
                { title: t("runReview.repeat"), dataIndex: "duplicate_calls" },
                {
                  title: t("runReview.failedCount"),
                  dataIndex: "failed_calls",
                },
                { title: "Token", dataIndex: "tokens" },
              ]}
            />
          </Space>
        )}
      </Modal>
    </>
  );
}
