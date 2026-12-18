import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Modal, Progress, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import {
  clientUpdatesApi,
  installNativeClientUpdate,
  type ClientUpdateStatus,
} from "../../api/modules/clientUpdates";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { isDesktopShell } from "../../utils/desktopChrome";
import { apiErrorMessage } from "../../utils/apiError";
import { hasQueuedChatMessages } from "../Chat/hooks/useChatMessageQueue";

export default function ClientUpdateNotice() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const userId = user?.id;
  const [state, setState] = useState<ClientUpdateStatus | null>(null);
  const [open, setOpen] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [dismissed, setDismissed] = useState<number | null>(null);
  const [scheduled, setScheduled] = useState(false);
  const [confirmImmediate, setConfirmImmediate] = useState(false);
  const installing = useRef(false);
  const startingDownload = useRef(false);
  const readGeneration = useRef(0);
  const owner = useRef(user?.id);
  const consentOwner = useRef<number | undefined>();
  owner.current = user?.id;
  useEffect(() => {
    readGeneration.current += 1;
    setScheduled(false);
    setState(null);
    setDismissed(null);
    setOpen(false);
    setConfirmImmediate(false);
  }, [user?.id]);
  const load = useCallback(async () => {
    if (!isDesktopShell() || startingDownload.current) return;
    const identity = owner.current;
    const generation = readGeneration.current;
    try {
      const next = await clientUpdatesApi.status();
      if (identity === owner.current && generation === readGeneration.current)
        setState(next);
    } catch {
      /* Polling recovers without interrupting chat. */
    }
  }, []);
  useEffect(() => {
    if (!userId) return;
    void load();
    const timer = window.setInterval(
      () => void load(),
      open || scheduled ? 2000 : 30000,
    );
    return () => window.clearInterval(timer);
  }, [userId, open, scheduled, load]);
  useEffect(() => {
    const show = () => {
      const identity = owner.current;
      const generation = readGeneration.current;
      setDismissed(null);
      setOpen(true);
      void clientUpdatesApi
        .check()
        .then((next) => {
          if (
            identity === owner.current &&
            generation === readGeneration.current &&
            !startingDownload.current
          )
            setState(next);
        })
        .catch((err) => {
          if (
            identity === owner.current &&
            generation === readGeneration.current &&
            !startingDownload.current
          )
            setError(apiErrorMessage(err, t("clientUpdates.failed"), t));
        });
    };
    window.addEventListener("octop:show-client-update", show);
    return () => window.removeEventListener("octop:show-client-update", show);
  }, [t]);
  const install = useCallback(
    async (id: string, interrupt = false) => {
      if (installing.current) return;
      if (!interrupt && hasQueuedChatMessages()) {
        setScheduled(true);
        return;
      }
      installing.current = true;
      setWorking(true);
      setError("");
      try {
        const ready = interrupt
          ? await clientUpdatesApi.prepare(id, true)
          : await clientUpdatesApi.prepare(id);
        try {
          await installNativeClientUpdate(ready.job_id);
        } catch (err) {
          await clientUpdatesApi.abort(id);
          throw err;
        }
      } catch (err) {
        setScheduled(false);
        installing.current = false;
        setError(apiErrorMessage(err, t("clientUpdates.failed"), t));
        setWorking(false);
        await load();
      }
    },
    [load, t],
  );
  useEffect(() => {
    if (
      !state?.job ||
      !["downloaded", "waiting_idle"].includes(state.job.phase) ||
      !scheduled
    )
      return;
    if (
      consentOwner.current !== owner.current ||
      confirmImmediate ||
      state.busy ||
      hasQueuedChatMessages() ||
      state.job.target_version !== state.version ||
      !state.available
    )
      return;
    setScheduled(false);
    void install(state.job.id);
  }, [state, scheduled, confirmImmediate, install]);
  async function download() {
    const identity = owner.current;
    const generation = ++readGeneration.current;
    startingDownload.current = true;
    setWorking(true);
    setError("");
    consentOwner.current = owner.current;
    setScheduled(true);
    setState((current) => (current ? { ...current, job: null } : current));
    try {
      const next = await clientUpdatesApi.download();
      if (identity !== owner.current || generation !== readGeneration.current)
        return;
      // Discard reads started while the new job was being created, including
      // late replies describing the previous accepted installation.
      readGeneration.current += 1;
      setState(next);
      setOpen(true);
    } catch (err) {
      if (identity !== owner.current || generation !== readGeneration.current)
        return;
      readGeneration.current += 1;
      setScheduled(false);
      setError(apiErrorMessage(err, t("clientUpdates.failed"), t));
    } finally {
      startingDownload.current = false;
      setWorking(false);
    }
  }
  useEffect(() => {
    if (startingDownload.current) return;
    if (
      state &&
      (!state.available ||
        (state.job && state.job.target_version !== state.version) ||
        (state.job &&
          ["failed", "rolled_back", "cancelled", "accepted"].includes(
            state.job.phase,
          )))
    )
      setScheduled(false);
  }, [state]);
  if (!state?.supported) return null;
  const job = state.job;
  const downloaded =
    !!job && ["downloaded", "waiting_idle"].includes(job.phase);
  const superseded = downloaded && job.target_version !== state.version;
  const applying =
    installing.current ||
    (!!job &&
      [
        "applying",
        "backing_up",
        "ready_to_swap",
        "installing",
        "starting",
        "candidate_ready",
        "rolling_back",
      ].includes(job.phase));
  const show =
    (state.available && dismissed !== state.revision) ||
    (downloaded && !superseded && !open);
  return (
    <>
      {show && !open && (
        <Card
          size="small"
          style={{
            position: "fixed",
            right: 20,
            bottom: 24,
            maxWidth: 390,
            zIndex: 1200,
            boxShadow: "0 8px 28px #0002",
          }}
          aria-live="polite"
        >
          <Space direction="vertical">
            <Typography.Text strong>
              {t("clientUpdates.available", { version: state.version })}
            </Typography.Text>
            <Typography.Text type="secondary">
              {downloaded && !superseded
                ? t(`clientUpdates.phases.${job!.phase}`)
                : t("clientUpdates.memberHint")}
            </Typography.Text>
            {state.busy && (
              <Typography.Text>{t("clientUpdates.waitIdle")}</Typography.Text>
            )}
            <Space>
              {downloaded && !superseded && job && (
                <Button
                  type="primary"
                  loading={working}
                  onClick={() => {
                    setOpen(true);
                    if (state.busy || hasQueuedChatMessages()) {
                      setConfirmImmediate(true);
                    } else {
                      void install(job.id);
                    }
                  }}
                >
                  {t("clientUpdates.installNow")}
                </Button>
              )}
              <Button
                type={downloaded && !superseded ? "default" : "primary"}
                onClick={() => setOpen(true)}
              >
                {t("clientUpdates.viewUpdate")}
              </Button>
              <Button onClick={() => setDismissed(state.revision)}>
                {t("clientUpdates.later")}
              </Button>
            </Space>
          </Space>
        </Card>
      )}
      <Modal
        title={t("clientUpdates.title")}
        open={open}
        onCancel={() => {
          if (!applying) {
            setOpen(false);
            setConfirmImmediate(false);
          }
        }}
        footer={null}
        closable={!applying}
        maskClosable={false}
      >
        <Space direction="vertical" style={{ width: "100%" }} size="middle">
          <Typography.Text>
            {state.current_version} → {state.version || job?.target_version}
          </Typography.Text>
          <Alert type="info" message={t("clientUpdates.memberHint")} />
          {state.busy && (
            <Alert type="warning" message={t("clientUpdates.waitIdle")} />
          )}
          {superseded && (
            <Alert
              type="warning"
              message={t("clientUpdates.downloadSuperseded")}
            />
          )}
          {error && <Alert role="alert" type="error" message={error} />}
          {job?.error_code && (
            <Alert
              role="alert"
              type="error"
              message={t(`apiErrors.${job.error_code}`, {
                defaultValue: t("clientUpdates.failed"),
              })}
              description={job.error_detail || undefined}
            />
          )}
          {job && (
            <>
              <Typography.Text role="status">
                {t(`clientUpdates.phases.${job.phase}`)}
              </Typography.Text>
              <Progress
                percent={Math.min(
                  100,
                  Math.round(
                    (job.downloaded_bytes / Math.max(1, job.total_bytes)) * 100,
                  ),
                )}
              />
            </>
          )}
          <Typography.Paragraph
            style={{
              whiteSpace: "pre-wrap",
              maxHeight: 220,
              overflowY: "auto",
            }}
          >
            {state.notes}
          </Typography.Paragraph>
          {scheduled && (
            <Alert type="info" message={t("clientUpdates.scheduledIdle")} />
          )}
          <Space wrap>
            {scheduled && (
              <Button onClick={() => setScheduled(false)}>
                {t("clientUpdates.cancelScheduled")}
              </Button>
            )}
            {(!job ||
              superseded ||
              ["failed", "rolled_back", "cancelled", "accepted"].includes(
                job.phase,
              )) && (
              <Button
                type="primary"
                disabled={!state.available || scheduled}
                loading={working}
                onClick={() => void download()}
              >
                {t("clientUpdates.upgradeIdle")}
              </Button>
            )}
            {job && downloaded && !superseded && (
              <>
                <Button
                  type="primary"
                  loading={working}
                  disabled={!state.available || scheduled}
                  onClick={() => {
                    consentOwner.current = owner.current;
                    setScheduled(true);
                  }}
                >
                  {t(
                    scheduled
                      ? "clientUpdates.waitIdle"
                      : "clientUpdates.installIdle",
                  )}
                </Button>
                <Button
                  danger
                  disabled={!state.available || working || applying}
                  onClick={() => setConfirmImmediate(true)}
                >
                  {t("clientUpdates.installNow")}
                </Button>
              </>
            )}
            {job?.phase === "downloading" && (
              <Button
                onClick={() => {
                  setScheduled(false);
                  void clientUpdatesApi
                    .cancel(job.id)
                    .then(setState)
                    .catch((err) =>
                      setError(
                        apiErrorMessage(err, t("clientUpdates.failed"), t),
                      ),
                    );
                }}
              >
                {t("clientUpdates.cancelDownload")}
              </Button>
            )}
          </Space>
        </Space>
      </Modal>
      <Modal
        title={t("clientUpdates.installNowTitle")}
        open={confirmImmediate}
        onCancel={() => setConfirmImmediate(false)}
        okText={t("clientUpdates.interruptAndInstall")}
        cancelText={t("clientUpdates.keepWorking")}
        okButtonProps={{ danger: true, disabled: !state.available || working }}
        maskClosable={false}
        onOk={() => {
          if (!job || working || applying) return;
          setConfirmImmediate(false);
          setScheduled(false);
          void install(job.id, true);
        }}
      >
        <Typography.Paragraph>
          {t("clientUpdates.installNowWarning")}
        </Typography.Paragraph>
      </Modal>
    </>
  );
}
