import { useEffect, useState } from "react";
import {
  Button,
  Drawer,
  Empty,
  Modal,
  Popconfirm,
  Space,
  Tag,
  Typography,
  Alert,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  activityApi,
  type Run,
  type Version,
} from "../../../api/modules/activity";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { saveBlobAsFile } from "../../../utils/saveBlobAsFile";
import { message } from "../../../utils/antdMessage";
import { apiErrorMessage } from "../../../utils/apiError";

const active = new Set([
  "running",
  "retrying",
  "summarizing",
  "members",
  "recovering",
]);
export default function TurnActivity({
  agent,
  thread,
  streaming,
  refresh,
}: {
  agent: string;
  thread: string;
  streaming: boolean;
  refresh: () => unknown;
}) {
  const { t } = useTranslation();
  const tz = useServerTimezone();
  const [run, setRun] = useState<Run | null>(null);
  const [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(0);
  const [detail, setDetail] = useState(false);
  const [versions, setVersions] = useState<Version[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    let timer: number | undefined;
    let left = 3;
    async function poll() {
      try {
        const data = await activityApi.run(agent, thread);
        if (!live) return;
        setRun(data);
        if (streaming || active.has(data?.outcome ?? "") || --left > 0)
          timer = window.setTimeout(poll, streaming ? 2000 : 2500);
      } catch {
        if (live) setRun(null);
      }
    }
    void poll();
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [agent, thread, streaming, tick]);
  async function load() {
    try {
      setVersions(await activityApi.versions(agent, thread));
    } catch (e) {
      setError(apiErrorMessage(e, t("runReview.error")));
    }
  }
  async function recover(action: string, job?: string) {
    if (!run || busy || streaming) return;
    setBusy(true);
    setError("");
    try {
      await activityApi.recover(agent, thread, run, action, job);
      await refresh();
    } catch (e) {
      setError(apiErrorMessage(e, t("runReview.error")));
    } finally {
      setTick((v) => v + 1);
      setBusy(false);
    }
  }
  const controls = (action: string, job?: string) => (
    <Popconfirm
      title={t("runReview.confirm")}
      onConfirm={() => recover(action, job)}
      disabled={busy || streaming}
    >
      <Button size="small" loading={busy} disabled={streaming}>
        {t("runReview." + action)}
      </Button>
    </Popconfirm>
  );
  const status = (state: string) =>
    t("runReview." + state, { defaultValue: state });
  const remains = Math.max(
    0,
    Math.ceil((run?.retry_at ?? 0) - Date.now() / 1000),
  );
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        gap: 8,
        flexWrap: "wrap",
        padding: "3px 8px",
        fontSize: 12,
      }}
    >
      {run && (
        <>
          <Button
            size="small"
            type="text"
            onClick={() => {
              setError("");
              setDetail(true);
            }}
          >
            {t("runReview.activity")} · {status(run.outcome)}{" "}
            {run.retry_count > 0 &&
              t("runReview.retries", { n: run.retry_count })}{" "}
            {remains > 0 && t("runReview.retryAt", { n: remains })}
          </Button>
          {run.actions.length > 0 && (
            <Button type="link" size="small" onClick={() => setDetail(true)}>
              {t("runReview.detail")}
            </Button>
          )}
        </>
      )}
      <Button
        size="small"
        type="text"
        onClick={() => {
          setError("");
          setVersions([]);
          void load();
        }}
      >
        {t("runReview.files")}
      </Button>
      <Modal
        title={t("runReview.detail")}
        open={detail}
        footer={null}
        onCancel={() => setDetail(false)}
      >
        {run && (
          <Space direction="vertical" style={{ width: "100%" }} size="middle">
            <Space wrap>
              <Tag>{status(run.outcome)}</Tag>
              <span>{formatServerDateTime(run.started_at, tz)}</span>
              <span>{run.tokens.toLocaleString()} Token</span>
              <span>{t("runReview.calls", { n: run.tool_calls })}</span>
            </Space>
            {run.reports.map((r) => (
              <Space key={r.job_id} wrap>
                <strong>{r.name || r.agent_id}</strong>
                <Tag>{status(r.state)}</Tag>
                {r.state !== "done" &&
                  run.actions.includes("member") &&
                  controls("member", r.job_id)}
              </Space>
            ))}
            {run.actions.length > 0 && (
              <Typography.Text type="secondary">
                {t("runReview.recoverHint")}
              </Typography.Text>
            )}
            {run.actions
              .filter((a) => a !== "member")
              .map((a) => (
                <div key={a}>{controls(a)}</div>
              ))}
            {run.answer && (
              <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                {run.answer}
              </div>
            )}
          </Space>
        )}
        {error && <Alert type="error" message={error} />}
      </Modal>
      <Drawer
        title={t("runReview.files")}
        open={!!versions}
        onClose={() => setVersions(undefined)}
        width={460}
      >
        <Space direction="vertical" size="large" style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            {t("runReview.versionNote")}
          </Typography.Text>
          {error && <Alert type="error" message={error} />}
          {versions?.length === 0 && (
            <Empty description={t("runReview.empty")} />
          )}
          {versions?.map((v) => (
            <section key={v.version_id}>
              <div style={{ overflowWrap: "anywhere" }}>
                <Tag>{status(v.action)}</Tag>
                <b>{v.path}</b>
              </div>
              <Typography.Text type="secondary">
                {formatServerDateTime(v.created_at, tz)} ·{" "}
                {Math.ceil(v.byte_size / 1024)} KiB
              </Typography.Text>
              {v.has_before && (
                <div>
                  <Button
                    size="small"
                    type="link"
                    onClick={async () => {
                      try {
                        await saveBlobAsFile(
                          await activityApi.download(
                            agent,
                            thread,
                            v.version_id,
                          ),
                          v.path.split("/").pop() || "download",
                        );
                      } catch (e) {
                        setError(apiErrorMessage(e, t("runReview.error")));
                      }
                    }}
                  >
                    {t("runReview.download")}
                  </Button>
                  <Popconfirm
                    title={t("runReview.restoreConfirm")}
                    onConfirm={async () => {
                      setBusy(true);
                      setError("");
                      try {
                        await activityApi.restore(agent, thread, v.version_id);
                        await load();
                        message.success(t("runReview.restored"));
                      } catch (e) {
                        setError(apiErrorMessage(e, t("runReview.error")));
                      } finally {
                        setBusy(false);
                      }
                    }}
                  >
                    <Button
                      size="small"
                      disabled={busy || streaming || v.action === "pending"}
                    >
                      {t("runReview.restore")}
                    </Button>
                  </Popconfirm>
                </div>
              )}
            </section>
          ))}
        </Space>
      </Drawer>
    </div>
  );
}
