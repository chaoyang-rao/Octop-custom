import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import {
  Alert,
  Button,
  Input,
  Modal,
  Space,
  Steps,
  Tag,
  Typography,
} from "antd";
import { Copy, ExternalLink } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useLocation } from "react-router-dom";
import {
  FEISHU_PERSONAL_SOURCES,
  proactiveOnboardingApi as api,
  type EligibleOnboarding,
  type FeishuDeviceAttempt,
  type OnboardingStatus,
} from "../api/modules/proactiveOnboarding";
import { ProactiveOnboardingContext } from "../context/ProactiveOnboardingContext";
import { useCurrentUser } from "../hooks/useCurrentUser";
import { useDesktopChromeStyle } from "../hooks/useDesktopChrome";
import { message } from "../utils/antdMessage";
import { isNotFoundApiError, parseApiError } from "../utils/apiError";
import { copyText } from "../utils/copyText";
import { trustedFeishuOnboardingURL } from "../utils/desktopExternalLinks";
import styles from "./ProactiveOnboardingModal.module.less";

const POLL_MS = 2500;
const APP_ID = /^cli_[a-f0-9]{16}$/;

function rememberAutomaticPrompt(account: string, show: boolean): boolean {
  try {
    const key = `octop:proactive-onboarding:prompted:${account}`;
    if (show) sessionStorage.setItem(key, "1");
    return sessionStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

export function ProactiveOnboardingHost({ children }: { children: ReactNode }) {
  const desktop = Boolean(useDesktopChromeStyle());
  const user = useCurrentUser();
  const { pathname } = useLocation();
  const excluded =
    /^\/(?:admin|enterprise|companion|desktop-companion|login|setup|invite|welcome)(?:\/|$)/.test(
      pathname,
    );
  if (!user) return children;
  const account = `${user.id}:${user.username}`;
  return (
    <AccountOnboarding
      key={account}
      account={account}
      desktop={desktop}
      mayAutoPrompt={!excluded}
    >
      {children}
    </AccountOnboarding>
  );
}

function AccountOnboarding({
  account,
  desktop,
  mayAutoPrompt,
  children,
}: {
  account: string;
  desktop: boolean;
  mayAutoPrompt: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<OnboardingStatus | null>(null);
  const [open, setOpen] = useState<"auto" | "manual" | null>(null);
  const lifetime = useRef<AbortController>();
  const prompted = useRef(false);

  useEffect(() => {
    if (!desktop) return;
    const controller = new AbortController();
    lifetime.current = controller;
    void api
      .status(controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setStatus(result);
      })
      .catch(() => undefined);
    return () => {
      controller.abort();
      lifetime.current = undefined;
    };
  }, [desktop]);

  useEffect(() => {
    if (!mayAutoPrompt)
      setOpen((current) => (current === "auto" ? null : current));
  }, [mayAutoPrompt]);

  useEffect(() => {
    if (
      !desktop ||
      !mayAutoPrompt ||
      !status?.eligible ||
      !status.auto_prompt ||
      ["already_onboarded_local", "ready", "paused"].includes(status.status) ||
      status.local_migration_available ||
      prompted.current ||
      rememberAutomaticPrompt(account, false)
    )
      return;
    prompted.current = true;
    rememberAutomaticPrompt(account, true);
    setOpen("auto");
  }, [account, desktop, mayAutoPrompt, status]);

  const eligible = desktop && status?.eligible ? status : null;
  const entry = eligible
    ? {
        open: () => {
          const signal = lifetime.current?.signal;
          if (!signal) return;
          prompted.current = true;
          rememberAutomaticPrompt(account, true);
          void api
            .refresh(signal)
            .then((next) => {
              if (signal.aborted) return;
              setStatus(next);
              if (next.eligible) setOpen("manual");
            })
            .catch(() => {
              if (!signal.aborted)
                message.error(t("proactiveOnboarding.requestFailed"));
            });
        },
        migrationAvailable: Boolean(eligible.local_migration_available),
      }
    : null;
  return (
    <ProactiveOnboardingContext.Provider value={entry}>
      {children}
      {eligible &&
        (open === "manual" || (open === "auto" && mayAutoPrompt)) && (
          <ProactiveOnboardingModal
            key={eligible.mode}
            status={eligible}
            onStatus={setStatus}
            onClose={() => setOpen(null)}
          />
        )}
    </ProactiveOnboardingContext.Provider>
  );
}

function ExternalActions({
  value,
  type = "console",
  label,
  copyLabel,
}: {
  value?: string | null;
  type?: "console" | "authorization";
  label: string;
  copyLabel?: string;
}) {
  const url = trustedFeishuOnboardingURL(value, type);
  if (!url) return null;
  return (
    <Space wrap>
      <Button
        href={url}
        target="_blank"
        rel="noopener noreferrer"
        icon={<ExternalLink size={14} />}
      >
        {label}
      </Button>
      {copyLabel && <CopyButton label={copyLabel} value={url} />}
    </Space>
  );
}

function CopyButton({ label, value }: { label: string; value: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  return (
    <Button
      icon={<Copy size={14} />}
      onClick={async () => {
        const ok = await copyText(value);
        setCopied(ok);
        if (!ok) message.error(t("proactiveOnboarding.copyFailed"));
      }}
    >
      {copied ? t("proactiveOnboarding.copied") : label}
    </Button>
  );
}

function Check({ label, ok }: { label: string; ok?: boolean }) {
  const { t } = useTranslation();
  return (
    <li className={styles.check}>
      <span>{label}</span>
      <Tag color={ok === true ? "success" : ok === false ? "error" : "default"}>
        {t(
          ok === true
            ? "proactiveOnboarding.passed"
            : ok === false
            ? "proactiveOnboarding.failed"
            : "proactiveOnboarding.waiting",
        )}
      </Tag>
    </li>
  );
}

function startingStep(status: EligibleOnboarding) {
  if (status.status === "channel_bound") return 1;
  if (status.status === "events_verified" || status.status === "oauth_ready")
    return 2;
  return 0;
}

function ProactiveOnboardingModal({
  status,
  onStatus,
  onClose,
}: {
  status: EligibleOnboarding;
  onStatus: (status: OnboardingStatus) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const mode = status.mode;
  const [step, setStep] = useState(() => startingStep(status));
  const [migrating, setMigrating] = useState(false);
  const [appId, setAppId] = useState(
    () =>
      trustedFeishuOnboardingURL(status.links.permissions, "console")?.split(
        "/",
      )[4] ?? "",
  );
  const [appSecret, setAppSecret] = useState("");
  const [attempt, setAttempt] = useState<FeishuDeviceAttempt | null>(null);
  const [now, setNow] = useState(Date.now);
  const [error, setError] = useState<string>();
  const [pollInterrupted, setPollInterrupted] = useState(false);
  const [working, setWorking] = useState(false);
  const operation = useRef<AbortController>();
  const appIdField = useId();
  const secretField = useId();

  const pending = attempt?.status === "pending";
  const attemptId = attempt?.attempt_id;
  const remaining = pending
    ? Math.max(0, Math.ceil((attempt.expires_at * 1000 - now) / 1000))
    : 0;
  const pollingAuth = Boolean(pending && remaining && attemptId);
  const ready = status.status === "ready";
  const paused = status.status === "paused";
  const local = status.status === "already_onboarded_local";
  const canMigrate = mode === "cloud" && status.local_migration_available;
  const management = ready || paused || (local && !migrating);
  const granted =
    ready ||
    paused ||
    status.status === "oauth_ready" ||
    attempt?.status === "awaiting_confirmation" ||
    attempt?.status === "ready";
  const bound = Boolean(status.links.permissions);
  const pollBinding =
    step === 1 && bound && (!status.dm_verified || !status.ws_connected);
  const pollCard =
    step === 2 &&
    !management &&
    (status.status === "oauth_ready" ||
      attempt?.status === "awaiting_confirmation" ||
      attempt?.status === "ready");

  useEffect(() => () => operation.current?.abort(), []);

  useEffect(() => {
    if (!pending) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [pending]);

  useEffect(() => {
    if (!pollingAuth || !attemptId) return;
    const controller = new AbortController();
    let timer: number;
    async function poll(id: string) {
      try {
        const result = await api.oauthStatus(id, mode, controller.signal);
        if (controller.signal.aborted) return;
        if (result.attempt_id !== id)
          throw new Error("Mismatched authorization attempt");
        setPollInterrupted(false);
        setAttempt(result);
        if (result.status !== "pending") return;
      } catch (err) {
        if (controller.signal.aborted) return;
        if (isNotFoundApiError(err)) {
          setAttempt((current) =>
            current
              ? {
                  ...current,
                  status: "expired",
                  user_code: null,
                  verification_url: null,
                }
              : null,
          );
          return;
        }
        setPollInterrupted(true);
      }
      if (!controller.signal.aborted)
        timer = window.setTimeout(() => void poll(id), POLL_MS);
    }
    timer = window.setTimeout(() => void poll(attemptId), POLL_MS);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [attemptId, mode, pollingAuth, onStatus]);

  useEffect(() => {
    if (working || (!pollBinding && !pollCard)) return;
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const next = await api.refresh(controller.signal);
        if (!controller.signal.aborted) onStatus(next);
      } catch {
        // The explicit refresh button is available during a connection outage.
      }
      if (!controller.signal.aborted)
        timer = window.setTimeout(() => void poll(), POLL_MS);
    }
    timer = window.setTimeout(() => void poll(), POLL_MS);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [working, pollBinding, pollCard, onStatus]);

  async function run(action: (signal: AbortSignal) => Promise<void>) {
    if (operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setError(undefined);
    setWorking(true);
    try {
      await action(controller.signal);
    } catch (err) {
      if (!controller.signal.aborted) {
        const code = parseApiError(err)?.code;
        setError(
          code === "CHANNEL_BOT_ALREADY_BOUND" && migrating
            ? t("proactiveOnboarding.migrationBlocked")
            : code === "CHANNEL_BOT_ALREADY_BOUND" ||
              code === "CHANNEL_INVALID_CREDENTIALS"
            ? t(`apiErrors.${code}`)
            : t("proactiveOnboarding.requestFailed"),
        );
      }
    } finally {
      operation.current = undefined;
      if (!controller.signal.aborted) setWorking(false);
    }
  }

  function apply(
    action: (signal: AbortSignal) => Promise<OnboardingStatus>,
    close = false,
  ) {
    return run(async (signal) => {
      const next = await action(signal);
      if (signal.aborted) return;
      onStatus(next);
      if (close) onClose();
    });
  }

  function submitBot(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const credentials = { app_id: appId.trim(), app_secret: appSecret };
    setAppSecret("");
    if (!APP_ID.test(credentials.app_id) || credentials.app_secret.length < 8) {
      setError(t("proactiveOnboarding.invalidCredentials"));
      return;
    }
    void apply((signal) =>
      (migrating ? api.migrateCloud : api.bind)(credentials, mode, signal),
    );
  }

  function startAuthorization() {
    void run(async (signal) => {
      const next = await api.oauthStart(mode, signal);
      if (signal.aborted) return;
      setPollInterrupted(false);
      setNow(Date.now());
      setAttempt(next);
    });
  }

  const permissions = JSON.stringify(status.permissions, null, 2);
  const destination = APP_ID.test(appId)
    ? `https://open.feishu.cn/app/${appId}`
    : undefined;
  const attemptStage = pending && !remaining ? "expired" : attempt?.status;
  const oauthProblem =
    attemptStage &&
    !["pending", "awaiting_confirmation", "ready"].includes(attemptStage)
      ? t(
          mode === "local" && attemptStage === "identity_mismatch"
            ? "proactiveOnboarding.localIdentityMismatch"
            : `proactiveOnboarding.oauthState.${attemptStage}`,
        )
      : undefined;

  return (
    <Modal
      title={t("proactiveOnboarding.title")}
      width={640}
      open
      onCancel={onClose}
      footer={
        <div className={styles.footer}>
          {management ? (
            <Button onClick={onClose}>{t("common.close")}</Button>
          ) : (
            <Space wrap>
              <Button
                type="text"
                disabled={working}
                onClick={() =>
                  void apply((signal) => api.snooze(mode, signal), true)
                }
              >
                {t("proactiveOnboarding.snooze")}
              </Button>
              <Button
                type="text"
                disabled={working}
                onClick={() =>
                  void apply((signal) => api.dismiss(mode, signal), true)
                }
              >
                {t("proactiveOnboarding.dismiss")}
              </Button>
            </Space>
          )}
          {!management && (
            <Space wrap>
              {step > 0 && (
                <Button onClick={() => setStep((value) => value - 1)}>
                  {t("proactiveOnboarding.back")}
                </Button>
              )}
              {step < 2 && (
                <Button
                  type="primary"
                  disabled={
                    step === 1 && (!status.dm_verified || !status.ws_connected)
                  }
                  onClick={() => setStep((value) => value + 1)}
                >
                  {t(
                    step === 0
                      ? "proactiveOnboarding.continueConnect"
                      : "proactiveOnboarding.continueAuthorize",
                  )}
                </Button>
              )}
            </Space>
          )}
        </div>
      }
    >
      <div className={styles.panel}>
        <Space direction="vertical" align="start" size={4}>
          <Tag color={mode === "cloud" ? "blue" : "default"}>
            {t(`proactiveOnboarding.mode.${mode}.label`)}
          </Tag>
          <Typography.Text type="secondary">
            {t(`proactiveOnboarding.mode.${mode}.description`)}
          </Typography.Text>
        </Space>
        {!management && (
          <Steps
            className={styles.steps}
            current={step}
            size="small"
            responsive={false}
            items={[
              { title: t("proactiveOnboarding.stepBuild") },
              { title: t("proactiveOnboarding.stepConnect") },
              { title: t("proactiveOnboarding.stepAuthorize") },
            ]}
          />
        )}
        {error && <Alert showIcon type="error" message={error} />}
        {management && local && (
          <section className={styles.surface}>
            <Typography.Title level={5} className={styles.heading}>
              {t("proactiveOnboarding.localTitle")}
            </Typography.Title>
            {canMigrate && (
              <Typography.Paragraph className={styles.description}>
                {t("proactiveOnboarding.localDescription")}
              </Typography.Paragraph>
            )}
            <Space>
              {canMigrate ? (
                <Button
                  type="primary"
                  onClick={() => {
                    setMigrating(true);
                    setStep(1);
                  }}
                >
                  {t("proactiveOnboarding.migrate")}
                </Button>
              ) : (
                <Button
                  loading={working}
                  onClick={() =>
                    void apply((signal) => api.pause(mode, signal))
                  }
                >
                  {t("proactiveOnboarding.pause")}
                </Button>
              )}
            </Space>
          </section>
        )}
        {management && !local && (
          <section className={styles.surface}>
            <Typography.Title level={5} className={styles.heading}>
              {t(
                ready
                  ? "proactiveOnboarding.ready"
                  : "proactiveOnboarding.paused",
              )}
            </Typography.Title>
            <Typography.Text type="secondary">
              {t("proactiveOnboarding.schedule", { time: status.push_time })}
            </Typography.Text>
            <ul className={styles.checks}>
              <Check
                label={t("proactiveOnboarding.handshake")}
                ok={status.ws_connected ? true : undefined}
              />
              {FEISHU_PERSONAL_SOURCES.map((source) => (
                <Check
                  key={source}
                  label={t(`proactiveOnboarding.sources.${source}`)}
                  ok
                />
              ))}
            </ul>
            <Space wrap>
              <Button
                loading={working}
                onClick={() =>
                  void apply((signal) =>
                    (paused ? api.resume : api.pause)(mode, signal),
                  )
                }
              >
                {t(
                  paused
                    ? "proactiveOnboarding.resume"
                    : "proactiveOnboarding.pause",
                )}
              </Button>
              <Button
                disabled={working}
                onClick={() => void apply(api.refresh)}
              >
                {t("proactiveOnboarding.refresh")}
              </Button>
            </Space>
          </section>
        )}
        {!management && step === 0 && (
          <section className={styles.surface}>
            <Typography.Paragraph className={styles.description}>
              {t("proactiveOnboarding.buildDescription")}
            </Typography.Paragraph>
            <ExternalActions
              value={status.links.create}
              label={t("proactiveOnboarding.openPlatform")}
              copyLabel={t("proactiveOnboarding.copyPlatformLink")}
            />
            <Typography.Text strong>
              {t("proactiveOnboarding.permissionsCaption")}
            </Typography.Text>
            <pre
              className={styles.permissionJson}
              tabIndex={0}
              aria-label={t("proactiveOnboarding.permissionsCaption")}
            >
              {permissions}
            </pre>
            <Space>
              <CopyButton
                label={t("proactiveOnboarding.copyPermissions")}
                value={permissions}
              />
            </Space>
          </section>
        )}
        {!management && step === 1 && (
          <section className={styles.surface}>
            <Typography.Paragraph className={styles.description}>
              {t(
                migrating && !bound
                  ? "proactiveOnboarding.migrationPrepare"
                  : "proactiveOnboarding.connectionDescription",
              )}
            </Typography.Paragraph>
            {(!bound || !status.ws_connected) && (
              <form
                onSubmit={submitBot}
                autoComplete="off"
                className={styles.panel}
              >
                <div className={styles.field}>
                  <label htmlFor={appIdField}>App ID</label>
                  <Input
                    id={appIdField}
                    value={appId}
                    required
                    maxLength={20}
                    spellCheck={false}
                    placeholder="cli_…"
                    onChange={(event) => setAppId(event.target.value)}
                  />
                </div>
                <div className={styles.field}>
                  <label htmlFor={secretField}>App Secret</label>
                  <Input.Password
                    id={secretField}
                    value={appSecret}
                    onChange={(event) => setAppSecret(event.target.value)}
                    required
                    minLength={8}
                    autoComplete="new-password"
                    maxLength={256}
                  />
                </div>
                <Space>
                  <Button type="primary" htmlType="submit" loading={working}>
                    {t("proactiveOnboarding.connect")}
                  </Button>
                </Space>
              </form>
            )}
            <ul className={styles.checks}>
              <Check
                label={t("proactiveOnboarding.credentials")}
                ok={bound || undefined}
              />
              <Check
                label={t("proactiveOnboarding.handshake")}
                ok={status.ws_connected || undefined}
              />
              <Check
                label={t("proactiveOnboarding.published")}
                ok={status.dm_verified || undefined}
              />
              <Check
                label={t("proactiveOnboarding.ownerDm")}
                ok={status.dm_verified || undefined}
              />
            </ul>
            <ExternalActions
              value={
                status.links.permissions ??
                (destination && `${destination}/auth`)
              }
              label={t("proactiveOnboarding.openPermissions")}
              copyLabel={t("proactiveOnboarding.copyPermissionsLink")}
            />
            <ExternalActions
              value={
                status.links.events ?? (destination && `${destination}/event`)
              }
              label={t("proactiveOnboarding.openEvents")}
              copyLabel={t("proactiveOnboarding.copyEventsLink")}
            />
            {bound && (
              <Space wrap>
                <Button
                  disabled={working}
                  onClick={() => void apply(api.refresh)}
                >
                  {t("proactiveOnboarding.refresh")}
                </Button>
              </Space>
            )}
          </section>
        )}
        {!management && step === 2 && (
          <section className={styles.surface}>
            {!granted && (
              <Typography.Paragraph className={styles.description}>
                {t("proactiveOnboarding.authorizationDescription")}
              </Typography.Paragraph>
            )}
            {pollingAuth && attempt && (
              <>
                <Typography.Text type="secondary">
                  {t("proactiveOnboarding.expiresIn", {
                    time: `${Math.floor(remaining / 60)}:${String(
                      remaining % 60,
                    ).padStart(2, "0")}`,
                  })}
                </Typography.Text>
                <Space wrap>
                  {attempt.user_code && (
                    <>
                      <Typography.Text code className={styles.code}>
                        {attempt.user_code}
                      </Typography.Text>
                      <CopyButton
                        label={t("proactiveOnboarding.copyCode")}
                        value={attempt.user_code}
                      />
                    </>
                  )}
                  <ExternalActions
                    value={attempt.verification_url}
                    type="authorization"
                    label={t("proactiveOnboarding.openAuthorization")}
                  />
                  <Button
                    type="text"
                    onClick={() => {
                      setPollInterrupted(false);
                      setAttempt({
                        ...attempt,
                        status: "cancelled",
                        user_code: null,
                        verification_url: null,
                      });
                    }}
                  >
                    {t("proactiveOnboarding.stopWaiting")}
                  </Button>
                </Space>
              </>
            )}
            {pollInterrupted && pollingAuth && (
              <Alert
                type="warning"
                showIcon
                message={t("proactiveOnboarding.pollInterrupted")}
              />
            )}
            {oauthProblem && (
              <Alert type="info" showIcon message={oauthProblem} />
            )}
            {!granted && !pollingAuth && (
              <Space>
                <Button
                  type="primary"
                  loading={working}
                  onClick={startAuthorization}
                >
                  {t(
                    attempt
                      ? "proactiveOnboarding.retryAuthorization"
                      : "proactiveOnboarding.startAuthorization",
                  )}
                </Button>
              </Space>
            )}
            <ul className={styles.checks}>
              {FEISHU_PERSONAL_SOURCES.map((source) => (
                <Check
                  key={source}
                  label={t(`proactiveOnboarding.sources.${source}`)}
                  ok={granted ? true : attempt?.sources?.[source]}
                />
              ))}
            </ul>
            {granted && (
              <Alert
                type={status.welcome_uncertain ? "warning" : "info"}
                showIcon
                message={t(
                  status.welcome_sent
                    ? "proactiveOnboarding.confirmInFeishu"
                    : status.welcome_uncertain
                    ? "proactiveOnboarding.deliveryUncertain"
                    : "proactiveOnboarding.welcomePending",
                )}
              />
            )}
            {granted && (
              <Space wrap>
                <Button
                  disabled={working}
                  onClick={() => void apply(api.refresh)}
                >
                  {t("proactiveOnboarding.refresh")}
                </Button>
                {status.status === "oauth_ready" &&
                  !status.welcome_sent &&
                  !status.welcome_uncertain && (
                    <Button
                      disabled={!status.ws_connected || working}
                      onClick={() =>
                        void apply((signal) => api.resumeWelcome(mode, signal))
                      }
                    >
                      {t("proactiveOnboarding.resumeWelcome")}
                    </Button>
                  )}
              </Space>
            )}
          </section>
        )}
      </div>
    </Modal>
  );
}
