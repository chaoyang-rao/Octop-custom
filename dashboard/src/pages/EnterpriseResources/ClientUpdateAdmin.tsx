import {
  Fragment,
  useEffect,
  useMemo,
  useState,
  type CSSProperties,
} from "react";
import {
  Alert,
  Button,
  Input,
  Modal,
  Radio,
  Segmented,
  Select,
  Table,
  Tag,
  Tooltip,
  theme,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  clientUpdatesApi,
  type ClientDeviceReport,
  type ClientUpdateAdmin as AdminState,
  type ClientReleaseOption,
} from "../../api/modules/clientUpdates";
import {
  enterpriseMcpApi,
  type EnterpriseMcpMember,
} from "../../api/modules/enterpriseMcp";
import { apiErrorMessage } from "../../utils/apiError";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import {
  deviceCategory,
  latestDeviceReports,
  matchesDeviceSearch,
  type DeviceFilter,
} from "./clientUpdateDevices";
import styles from "./ClientUpdateAdmin.module.less";

const filters: DeviceFilter[] = [
  "all",
  "attention",
  "pending",
  "latest",
  "other",
];

export default function ClientUpdateAdmin() {
  const { t } = useTranslation();
  const { token } = theme.useToken();
  const timezone = useServerTimezone();
  const [state, setState] = useState<AdminState | null>(null);
  const [releases, setReleases] = useState<ClientReleaseOption[]>([]);
  const [checked, setChecked] = useState(false);
  const [tag, setTag] = useState<string>();
  const [members, setMembers] = useState<EnterpriseMcpMember[]>([]);
  const [audience, setAudience] = useState<string[]>([]);
  const [scope, setScope] = useState<"all" | "selected">("all");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [product, setProduct] = useState("octop-desktop");
  const [filter, setFilter] = useState<DeviceFilter>("all");
  const [keyword, setKeyword] = useState("");
  const [details, setDetails] = useState<ClientDeviceReport | null>(null);
  const [confirmAction, setConfirmAction] = useState<
    "publish" | "withdraw" | null
  >(null);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await action();
    } catch (err) {
      setError(apiErrorMessage(err, t("clientUpdates.failed"), t));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    let active = true;
    setBusy(true);
    void Promise.all([clientUpdatesApi.admin(), enterpriseMcpApi.members()])
      .then(([next, people]) => {
        if (!active) return;
        setState(next);
        setMembers(people);
        const selected = next.published?.release.allowed_subjects || [];
        setAudience(selected);
        setScope(selected.length ? "selected" : "all");
      })
      .catch((err) => {
        if (active)
          setError(apiErrorMessage(err, t("clientUpdates.failed"), t));
      })
      .finally(() => {
        if (active) setBusy(false);
      });
    return () => {
      active = false;
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const published = state?.published;
  const activeRelease = published?.release.enabled ? published : null;
  const publishedVersion =
    product === "octop-companion"
      ? activeRelease?.companion?.release.enabled
        ? activeRelease.companion.release.version
        : undefined
      : activeRelease?.release.version;
  const devices = useMemo(
    () =>
      latestDeviceReports(state?.devices || []).filter(
        (row) => (row.product || "octop-desktop") === product,
      ),
    [state?.devices, product],
  );
  const counts = Object.fromEntries(
    filters.map((key) => [
      key,
      key === "all"
        ? devices.length
        : devices.filter((row) => deviceCategory(row, publishedVersion) === key)
            .length,
    ]),
  );
  const visible = devices.filter(
    (row) =>
      (filter === "all" || deviceCategory(row, publishedVersion) === filter) &&
      matchesDeviceSearch(row, keyword),
  );
  const audienceValues = scope === "all" ? [] : audience;
  const audienceLabel =
    scope === "all"
      ? t("clientUpdates.scopeAll")
      : t("clientUpdates.selectedCount", { count: audience.length });
  const unloadedHint = t(
    busy ? "clientUpdates.loadingState" : "clientUpdates.loadFailedHint",
  );
  const publishBlock = !state
    ? unloadedHint
    : busy
    ? t("clientUpdates.actionBusy")
    : !state.signing_configured
    ? t("clientUpdates.noSigner")
    : !state.draft
    ? t("clientUpdates.noDraftHint")
    : scope === "selected" && !audience.length
    ? t("clientUpdates.selectMembersHint")
    : "";
  const withdrawBlock = busy
    ? t("clientUpdates.actionBusy")
    : !activeRelease
    ? t("clientUpdates.noActiveHint")
    : "";
  const importBlock = busy
    ? t("clientUpdates.actionBusy")
    : !state
    ? unloadedHint
    : !tag
    ? t(
        checked
          ? "clientUpdates.selectReleaseHint"
          : "clientUpdates.checkFirstHint",
      )
    : "";
  const phaseLabel = (row: ClientDeviceReport) =>
    t(
      deviceCategory(row, publishedVersion) === "latest"
        ? "clientUpdates.filters.latest"
        : row.phase === "idle"
        ? "clientUpdates.reportedIdle"
        : `clientUpdates.phases.${row.phase}`,
      { defaultValue: row.phase },
    );
  const resultText = (row: ClientDeviceReport) =>
    row.error_code
      ? t(`apiErrors.${row.error_code}`, {
          defaultValue: t("clientUpdates.unknownReason"),
        })
      : phaseLabel(row);
  const css = {
    "--cu-surface": token.colorBgContainer,
    "--cu-subtle": token.colorFillAlter,
    "--cu-text": token.colorText,
    "--cu-muted": token.colorTextSecondary,
    "--cu-border": token.colorBorderSecondary,
    "--cu-primary": token.colorPrimary,
    "--cu-selected": token.colorPrimaryBg,
    "--cu-error": token.colorError,
  } as CSSProperties;

  return (
    <div className={styles.panel} style={css}>
      {error && <Alert role="alert" type="error" showIcon message={error} />}
      {state && !state.signing_configured && (
        <Alert type="warning" showIcon message={t("clientUpdates.noSigner")} />
      )}
      <section
        className={styles.section}
        aria-labelledby="release-publish-title"
      >
        <div className={styles.heading}>
          <h2 id="release-publish-title">{t("clientUpdates.publishTitle")}</h2>
          <Button
            disabled={busy}
            onClick={() =>
              void run(async () => {
                const [next, people] = await Promise.all([
                  clientUpdatesApi.admin(),
                  enterpriseMcpApi.members(),
                ]);
                setState(next);
                setMembers(people);
                if (!state) {
                  const selected =
                    next.published?.release.allowed_subjects || [];
                  setAudience(selected);
                  setScope(selected.length ? "selected" : "all");
                }
              })
            }
          >
            {t("common.refresh")}
          </Button>
        </div>
        <div className={styles.releaseGrid}>
          <div className={styles.preparation}>
            <h3 className={styles.step}>{t("clientUpdates.prepareTitle")}</h3>
            <div className={styles.formRow}>
              <Button
                loading={busy}
                onClick={() =>
                  void run(async () => {
                    const next = await clientUpdatesApi.releases();
                    setReleases(next);
                    setChecked(true);
                    if (!next.some((item) => item.tag === tag))
                      setTag(undefined);
                  })
                }
              >
                {t("clientUpdates.findReleases")}
              </Button>
              <Select
                className={styles.releaseSelect}
                aria-label={t("clientUpdates.selectRelease")}
                placeholder={t("clientUpdates.selectRelease")}
                value={tag}
                disabled={!checked || !releases.length || busy}
                options={releases.map((item) => ({
                  value: item.tag,
                  label: item.companion_version
                    ? t("clientUpdates.bundleVersion", {
                        client: item.version,
                        companion: item.companion_version,
                      })
                    : item.version,
                }))}
                onChange={setTag}
              />
              <Tooltip title={importBlock}>
                <span>
                  <Button
                    disabled={!!importBlock}
                    onClick={() =>
                      void run(async () =>
                        setState(
                          await clientUpdatesApi.import(tag!, state!.etag),
                        ),
                      )
                    }
                  >
                    {t("clientUpdates.importDraft")}
                  </Button>
                </span>
              </Tooltip>
            </div>
            <div className={styles.muted} aria-live="polite">
              {t(
                !checked
                  ? "clientUpdates.checkFirstHint"
                  : !releases.length
                  ? "clientUpdates.noCompleteReleases"
                  : "clientUpdates.releasesFound",
                { count: releases.length },
              )}
            </div>
            <div className={styles.muted}>
              {t("clientUpdates.completeReleaseOnly")}
            </div>
            <div className={styles.scope}>
              <h3 className={styles.step}>{t("clientUpdates.scopeTitle")}</h3>
              <Radio.Group
                name="client-update-release-audience"
                value={scope}
                disabled={busy}
                onChange={(event) => setScope(event.target.value)}
              >
                <Radio value="all">{t("clientUpdates.scopeAll")}</Radio>
                <Radio value="selected">
                  {t("clientUpdates.scopeSelected")}
                </Radio>
              </Radio.Group>
              {scope === "selected" && (
                <Select
                  mode="multiple"
                  allowClear
                  disabled={busy}
                  aria-label={t("clientUpdates.audience")}
                  placeholder={t("clientUpdates.selectMembersHint")}
                  value={audience}
                  optionFilterProp="label"
                  options={members.map((member) => ({
                    value: member.subject,
                    label: member.display_name,
                  }))}
                  onChange={setAudience}
                />
              )}
              <div className={styles.muted}>
                {t("clientUpdates.sharedScopeHint")}
              </div>
            </div>
          </div>
          <div className={styles.versions}>
            <div className={styles.versionBox}>
              <div className={styles.versionHeading}>
                <span>{t("clientUpdates.onlineTitle")}</span>
                <Tag color={activeRelease ? "success" : "default"}>
                  {t(
                    !state
                      ? "clientUpdates.unknownState"
                      : activeRelease
                      ? "clientUpdates.active"
                      : published
                      ? "clientUpdates.withdrawn"
                      : "clientUpdates.notPublished",
                  )}
                </Tag>
              </div>
              {!state ? (
                <div className={styles.muted}>{unloadedHint}</div>
              ) : activeRelease ? (
                <>
                  <div className={styles.version}>
                    {t("clientUpdates.desktopProduct")} ·{" "}
                    {activeRelease.release.version}
                  </div>
                  {activeRelease.companion && (
                    <div className={styles.version}>
                      {t("clientUpdates.companionProduct")} ·{" "}
                      {activeRelease.companion.release.version}
                    </div>
                  )}
                  <div className={styles.muted}>
                    {formatServerDateTime(
                      activeRelease.release.published_at,
                      timezone,
                    )}
                  </div>
                </>
              ) : (
                <>
                  <div>{t("clientUpdates.noActiveRelease")}</div>
                  {published && (
                    <div className={styles.muted}>
                      {t("clientUpdates.lastPublished", {
                        version: published.release.version,
                      })}
                    </div>
                  )}
                  <div className={styles.muted}>
                    {t("clientUpdates.withdrawnHint")}
                  </div>
                </>
              )}
            </div>
            <div className={styles.versionBox}>
              <div className={styles.versionHeading}>
                <span>{t("clientUpdates.draftTitle")}</span>
                <Tag color={state?.draft ? "processing" : "default"}>
                  {t(
                    !state
                      ? "clientUpdates.unknownState"
                      : state.draft
                      ? "clientUpdates.draftReady"
                      : "clientUpdates.noDraft",
                  )}
                </Tag>
              </div>
              {state?.draft ? (
                <>
                  <div className={styles.version}>
                    {t("clientUpdates.desktopProduct")} · {state.draft.version}
                  </div>
                  <div className={styles.version}>
                    {t("clientUpdates.companionProduct")} ·{" "}
                    {state.draft.companion?.version ||
                      t("clientUpdates.companionNotIncluded")}
                  </div>
                  {!state.draft.companion && (
                    <Alert
                      type="warning"
                      showIcon
                      message={t("clientUpdates.companionMissing")}
                    />
                  )}
                </>
              ) : (
                <div className={styles.muted}>
                  {state ? t("clientUpdates.noDraftHint") : unloadedHint}
                </div>
              )}
            </div>
          </div>
        </div>
        <div className={styles.actions}>
          <span className={styles.actionHint} role="status">
            {publishBlock ||
              t("clientUpdates.readyHint", { audience: audienceLabel })}
          </span>
          <Tooltip title={withdrawBlock}>
            <span>
              <Button
                danger
                disabled={!!withdrawBlock}
                onClick={() => setConfirmAction("withdraw")}
              >
                {t("clientUpdates.withdraw")}
              </Button>
            </span>
          </Tooltip>
          <Tooltip title={publishBlock}>
            <span>
              <Button
                type="primary"
                loading={busy}
                disabled={!!publishBlock}
                onClick={() => setConfirmAction("publish")}
              >
                {t(
                  state?.draft?.companion
                    ? "clientUpdates.publishTogether"
                    : "clientUpdates.publish",
                )}
              </Button>
            </span>
          </Tooltip>
        </div>
      </section>
      <section
        className={styles.section}
        aria-labelledby="update-devices-title"
      >
        <div className={styles.heading}>
          <h2 id="update-devices-title">{t("clientUpdates.devicesTitle")}</h2>
          <Segmented
            name="client-update-device-product"
            aria-label={t("clientUpdates.productFilter")}
            value={product}
            onChange={(value) => {
              setProduct(value);
            }}
            options={[
              {
                value: "octop-desktop",
                label: t("clientUpdates.desktopProduct"),
              },
              {
                value: "octop-companion",
                label: t("clientUpdates.companionProduct"),
              },
            ]}
          />
        </div>
        <div className={styles.muted}>
          {t("clientUpdates.latestReportHint")}
        </div>
        <div className={styles.toolbar}>
          <div
            className={styles.filters}
            role="group"
            aria-label={t("clientUpdates.statusFilter")}
          >
            {filters.map((key) => (
              <button
                key={key}
                type="button"
                className={styles.filter}
                aria-pressed={filter === key}
                onClick={() => setFilter(key)}
              >
                {t(`clientUpdates.filters.${key}`)} <span>{counts[key]}</span>
              </button>
            ))}
          </div>
          <Input.Search
            className={styles.search}
            allowClear
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            aria-label={t("clientUpdates.searchDevices")}
            placeholder={t("clientUpdates.searchDevices")}
          />
        </div>
        <Table<ClientDeviceReport>
          className={styles.table}
          size="small"
          tableLayout="fixed"
          dataSource={visible}
          rowKey={(row) => `${row.product || "octop-desktop"}:${row.device_id}`}
          loading={busy}
          scroll={{ x: 1335 }}
          pagination={{ pageSize: 15, showSizeChanger: false }}
          locale={{
            emptyText: !state
              ? unloadedHint
              : t(
                  keyword || filter !== "all"
                    ? "clientUpdates.noMatchingDevices"
                    : "clientUpdates.noDevices",
                ),
          }}
          columns={[
            {
              title: t("clientUpdates.member"),
              dataIndex: "display_name",
              width: 100,
              className: styles.nowrap,
              ellipsis: true,
              render: (value) => value || "—",
            },
            {
              title: t("clientUpdates.device"),
              width: 190,
              render: (_, row) => (
                <>
                  <span
                    className={styles.deviceName}
                    title={row.device_name || row.device_id}
                  >
                    {row.device_name || row.device_id.slice(0, 12)}
                  </span>
                  <span className={styles.muted}>{row.platform}</span>
                </>
              ),
            },
            {
              title: t("clientUpdates.currentVersion"),
              width: 220,
              className: `${styles.nowrap} ${styles.version}`,
              dataIndex: "current_version",
            },
            {
              title: t("clientUpdates.targetVersion"),
              width: 220,
              className: `${styles.nowrap} ${styles.version}`,
              dataIndex: "target_version",
              render: (value) => value || "—",
            },
            {
              title: t("clientUpdates.phaseTitle"),
              width: 140,
              className: styles.nowrap,
              render: (_, row) => (
                <Tag
                  color={
                    deviceCategory(row, publishedVersion) === "attention"
                      ? "error"
                      : deviceCategory(row, publishedVersion) === "latest"
                      ? "success"
                      : deviceCategory(row, publishedVersion) === "pending"
                      ? "processing"
                      : "default"
                  }
                >
                  {phaseLabel(row)}
                </Tag>
              ),
            },
            {
              title: t("clientUpdates.lastSeen"),
              width: 165,
              className: styles.nowrap,
              dataIndex: "last_seen_at",
              render: (value) => formatServerDateTime(value, timezone),
            },
            {
              title: t("clientUpdates.result"),
              width: 220,
              render: (_, row) => (
                <div className={styles.result}>
                  {row.error_code && <code>{row.error_code}</code>}
                  <span>{resultText(row)}</span>
                </div>
              ),
            },
            {
              title: t("common.actions"),
              width: 80,
              className: styles.nowrap,
              render: (_, row) => (
                <Button
                  type="link"
                  size="small"
                  onClick={() => setDetails(row)}
                >
                  {t("clientUpdates.details")}
                </Button>
              ),
            },
          ]}
        />
        <div className={styles.muted}>{t("clientUpdates.bootstrapHint")}</div>
      </section>
      <Modal
        open={!!details}
        title={t("clientUpdates.detailsTitle")}
        footer={null}
        onCancel={() => setDetails(null)}
      >
        {details && (
          <dl className={styles.details}>
            {[
              [t("clientUpdates.member"), details.display_name || "—"],
              [t("clientUpdates.device"), details.device_name || "—"],
              [t("clientUpdates.deviceId"), details.device_id],
              [t("clientUpdates.platform"), details.platform],
              [t("clientUpdates.currentVersion"), details.current_version],
              [t("clientUpdates.targetVersion"), details.target_version || "—"],
              [t("clientUpdates.phaseTitle"), phaseLabel(details)],
              [
                t("clientUpdates.lastSeen"),
                formatServerDateTime(details.last_seen_at, timezone),
              ],
              [t("clientUpdates.errorCode"), details.error_code || "—"],
              [t("clientUpdates.result"), resultText(details)],
            ].map(([label, value]) => (
              <Fragment key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </Fragment>
            ))}
          </dl>
        )}
      </Modal>
      <Modal
        open={!!confirmAction}
        title={t(
          confirmAction === "withdraw"
            ? "clientUpdates.confirmWithdraw"
            : "clientUpdates.confirmPublish",
        )}
        okText={t("common.confirm")}
        cancelText={t("common.cancel")}
        confirmLoading={busy}
        cancelButtonProps={{ disabled: busy }}
        closable={!busy}
        maskClosable={!busy}
        onCancel={() => {
          if (!busy) setConfirmAction(null);
        }}
        onOk={() => {
          if (
            !state ||
            busy ||
            (confirmAction === "publish" ? !!publishBlock : !!withdrawBlock)
          )
            return;
          void run(async () => {
            setState(
              confirmAction === "withdraw"
                ? await clientUpdatesApi.withdraw(state.etag)
                : await clientUpdatesApi.publish(state.etag, audienceValues),
            );
            setConfirmAction(null);
          });
        }}
      >
        {confirmAction === "withdraw" ? (
          <p>{t("clientUpdates.withdrawnHint")}</p>
        ) : (
          <>
            <p className={styles.version}>
              {state?.draft?.version}
              {state?.draft?.companion && ` · ${state.draft.companion.version}`}
            </p>
            <p>
              {t("clientUpdates.audience")}：{audienceLabel}
            </p>
            {scope === "selected" && (
              <p>
                {audience
                  .map(
                    (subject) =>
                      members.find((person) => person.subject === subject)
                        ?.display_name || subject,
                  )
                  .join("、")}
              </p>
            )}
            <p>{t("clientUpdates.adminHint")}</p>
          </>
        )}
      </Modal>
    </div>
  );
}
