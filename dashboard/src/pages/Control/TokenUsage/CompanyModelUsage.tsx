import {
  Alert,
  Button,
  DatePicker,
  Dropdown,
  Progress,
  Segmented,
  Select,
  Table,
  Tag,
  Tooltip,
  theme,
} from "antd";
import { useEffect, useMemo, useState, type CSSProperties } from "react";
import dayjs, { type Dayjs } from "dayjs";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import type {
  EstimateQuery,
  CompanyUsageRow,
} from "../../../api/modules/companyUsage";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import {
  formatServerDateTime,
  formatServerYmd,
} from "../../../utils/formatMessageTime";
import { saveBlobAsFile } from "../../../utils/saveBlobAsFile";
import { apiErrorMessage } from "../../../utils/apiError";
import {
  filterCompanyRows,
  groupCompanyRows,
  usageChange,
  usageCsv,
  usageGrowth,
  usageMetrics,
  usageTotals,
  type CompanyUsageView,
  type UsageDisplayRow,
} from "./companyUsageData";
import { useCompanyUsage } from "./useCompanyUsage";
import CompanyUsageTrend from "./CompanyUsageTrend";
import CompanyUsageEstimates from "./CompanyUsageEstimates";
import styles from "./CompanyModelUsage.module.less";

export default function CompanyModelUsage({
  active = true,
}: {
  active?: boolean;
}) {
  const { t } = useTranslation();
  const { token } = theme.useToken();
  const defaultTimezone = useServerTimezone();
  const [days, setDays] = useState<number | "custom">(30);
  const [range, setRange] = useState<[Dayjs, Dayjs] | null>(null);
  const [member, setMember] = useState<number>();
  const [model, setModel] = useState<string>();
  const [view, setView] = useState<CompanyUsageView>("detail");
  const [day, setDay] = useState<string>();
  const [page, setPage] = useState(1);
  const [estimateQuery, setEstimateQuery] = useState<EstimateQuery | null>(
    null,
  );
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");
  useEffect(() => {
    if (!active) setEstimateQuery(null);
  }, [active]);
  const query =
    days === "custom" && range
      ? new URLSearchParams({
          start: range[0].format("YYYY-MM-DD"),
          end: range[1].format("YYYY-MM-DD"),
        }).toString()
      : `days=${days === "custom" ? 30 : days}`;
  const { data, loading, refreshing, error, paused, refresh } = useCompanyUsage(
    query,
    active && (days !== "custom" || !!range),
  );
  const timezone = data?.timezone || defaultTimezone;
  const selectedWindow =
    data?.day_windows?.find((item) => item.day === day) || data;
  const rangeStart = range?.[0].format("YYYY-MM-DD");
  const rangeEnd = range?.[1].format("YYYY-MM-DD");
  useEffect(() => {
    setPage(1);
    setDay(undefined);
    setEstimateQuery(null);
  }, [days, rangeStart, rangeEnd]);
  useEffect(() => {
    setPage(1);
  }, [member, model, view, day]);
  const all = data?.rows || [];
  const rows = filterCompanyRows(
    day ? (data?.daily || []).filter((row) => row.day === day) : all,
    member,
    model,
  );
  const previous = filterCompanyRows(
    day
      ? (data?.previous_daily || []).filter((row) => row.day === day)
      : data?.previous_rows || [],
    member,
    model,
  );
  const displayed = groupCompanyRows(rows, view);
  const totals = usageTotals(rows);
  const before = usageTotals(previous);
  const comparisonAvailable =
    !!data &&
    Array.isArray(data.previous_rows) &&
    Number.isFinite(data.previous_start) &&
    Number.isFinite(data.previous_end);
  const growth = comparisonAvailable
    ? usageGrowth(displayed, previous, view)
    : new Set<string>();
  const members = useMemo(
    () => [
      ...new Map(
        [...(data?.rows || []), ...(data?.previous_rows || [])].map((row) => [
          row.user_id,
          row.member_name,
        ]),
      ).entries(),
    ],
    [data],
  );
  const models = [
    ...new Set(
      [...all, ...(data?.previous_rows || [])].map((row) => row.model),
    ),
  ];
  const warnings = (data?.quotas || []).filter(
    (row) =>
      (member === undefined || row.user_id === member) &&
      (row.quota === 0 || row.used >= row.quota * 0.8),
  );
  const labelFor = (row: CompanyUsageRow) =>
    view === "model" ? row.model : row.member_name;
  const openEstimates = (row: CompanyUsageRow) => {
    if (!data) return;
    setEstimateQuery({
      since: selectedWindow!.range_start,
      until: selectedWindow!.range_end,
      day,
      member_id: view === "model" ? member : row.user_id,
      model: view === "member" ? model : row.model,
    });
  };
  async function exportData(kind: "csv" | "xlsx") {
    if (!data || !displayed.length || loading) return;
    setExporting(true);
    setExportError("");
    try {
      const start = selectedWindow!.range_start;
      const end = selectedWindow!.range_end;
      const grid: (string | number)[][] = [
        [
          "range_start",
          "range_end_exclusive",
          "timezone",
          "generated_at",
          "scope",
          "view",
          "focus_day",
          "member_id",
          "member",
          "model",
          "requests",
          "input_tokens",
          "output_tokens",
          "total_tokens",
          "share_percent",
          "estimated_requests",
          "estimation_note",
          "previous_start",
          "previous_end_exclusive",
          "range_start_unix",
          "range_end_exclusive_unix",
          "previous_start_unix",
          "previous_end_exclusive_unix",
          "generated_at_unix",
          "comparison_available",
        ],
        ...displayed.map((row) => [
          formatServerDateTime(start, timezone),
          formatServerDateTime(end, timezone),
          timezone,
          formatServerDateTime(data.generated_at, timezone),
          data.scope,
          view,
          day || "",
          view === "model" ? member ?? "" : row.user_id,
          view === "model"
            ? members.find(([uid]) => uid === member)?.[1] ||
              t("companyUsage.allMembers")
            : row.member_name,
          view === "member" ? model || t("companyUsage.allModels") : row.model,
          row.requests,
          row.input_tokens,
          row.output_tokens,
          row.total_tokens,
          Number(row.share.toFixed(4)),
          row.estimated_requests,
          row.estimated_requests
            ? t("companyUsage.estimateExplanation")
            : `${t("companyUsage.actual")} · ${t(
                "companyUsage.historicalAccuracy",
              )}`,
          comparisonAvailable
            ? formatServerDateTime(selectedWindow!.previous_start, timezone)
            : "",
          comparisonAvailable
            ? formatServerDateTime(selectedWindow!.previous_end, timezone)
            : "",
          start,
          end,
          comparisonAvailable ? selectedWindow!.previous_start : "",
          comparisonAvailable ? selectedWindow!.previous_end : "",
          data.generated_at ?? "",
          comparisonAvailable ? 1 : 0,
        ]),
      ];
      let blob: Blob;
      if (kind === "csv")
        blob = new Blob([usageCsv(grid)], { type: "text/csv;charset=utf-8" });
      else {
        const xlsx = await import("xlsx");
        const book = xlsx.utils.book_new();
        xlsx.utils.book_append_sheet(
          book,
          xlsx.utils.aoa_to_sheet(grid),
          "Usage",
        );
        blob = new Blob(
          [xlsx.write(book, { type: "array", bookType: "xlsx" })],
          {
            type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          },
        );
      }
      await saveBlobAsFile(
        blob,
        `company-usage-${view}-${formatServerYmd(
          start * 1000,
          timezone,
        )}-${formatServerYmd((end - 1) * 1000, timezone)}.${kind}`,
      );
    } catch (err) {
      setExportError(apiErrorMessage(err, t("companyUsage.exportFailed"), t));
    } finally {
      setExporting(false);
    }
  }
  const css = {
    "--usage-surface": token.colorBgContainer,
    "--usage-text": token.colorText,
    "--usage-muted": token.colorTextSecondary,
    "--usage-primary": token.colorPrimary,
    "--usage-border": token.colorBorderSecondary,
    "--usage-warning": token.colorWarningText,
    "--usage-warning-bg": token.colorWarningBg,
    "--usage-warning-border": token.colorWarningBorder,
  } as CSSProperties;
  return (
    <div className={styles.panel} style={css}>
      <Alert
        type="info"
        showIcon
        message={t("companyUsage.hint")}
        description={t("companyUsage.periodHint")}
      />
      {error && (
        <Alert
          type={data ? "warning" : "error"}
          showIcon
          role="alert"
          message={error}
          description={data ? t("companyUsage.keptSnapshot") : undefined}
        />
      )}
      {exportError && <Alert type="error" role="alert" message={exportError} />}
      <div className={styles.toolbar}>
        <div className={styles.filters}>
          <Select
            aria-label={t("companyUsage.range")}
            value={days}
            onChange={(value) => {
              setDays(value);
              if (value === "custom" && !range) {
                const today = dayjs(formatServerYmd(new Date(), timezone));
                setRange([today.startOf("month"), today]);
              }
            }}
            options={[
              ...[1, 7, 30, 90, 366].map((value) => ({
                value,
                label: t("companyUsage.days", { count: value }),
              })),
              { value: "custom", label: t("companyUsage.customRange") },
            ]}
          />
          {days === "custom" && (
            <DatePicker.RangePicker
              popupClassName={styles.rangePopup}
              placeholder={[
                t("tokenUsage.rangeStart"),
                t("tokenUsage.rangeEnd"),
              ]}
              className={styles.rangeFilter}
              aria-label={t("companyUsage.customRange")}
              allowClear={false}
              value={range}
              onChange={(value) => {
                if (value?.[0] && value[1]) setRange([value[0], value[1]]);
              }}
              disabledDate={(value, info) =>
                value.format("YYYY-MM-DD") >
                  formatServerYmd(new Date(), timezone) ||
                !!(
                  info.from &&
                  Math.abs(
                    value.startOf("day").diff(info.from.startOf("day"), "day"),
                  ) >= 366
                )
              }
            />
          )}
          <Select
            aria-label={t("companyUsage.member")}
            className={styles.memberFilter}
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder={t("companyUsage.allMembers")}
            value={member}
            onChange={setMember}
            options={members.map(([value, label]) => ({ value, label }))}
          />
          <Select
            aria-label={t("companyUsage.model")}
            className={styles.modelFilter}
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder={t("companyUsage.allModels")}
            value={model}
            onChange={setModel}
            options={models.map((value) => ({ value, label: value }))}
          />
        </div>
        <Button onClick={refresh} loading={refreshing}>
          {t("common.refresh")}
        </Button>
        <Dropdown
          trigger={["click"]}
          menu={{
            items: [
              { key: "csv", label: "CSV" },
              { key: "xlsx", label: "XLSX" },
            ],
            onClick: ({ key }) => void exportData(key as "csv" | "xlsx"),
          }}
          disabled={!data || !displayed.length || loading || exporting}
        >
          <Button
            loading={exporting}
            disabled={!data || !displayed.length || loading}
          >
            {t("companyUsage.export")}
          </Button>
        </Dropdown>
      </div>
      <div className={styles.footer}>
        <Tag className={styles.scope}>
          {data
            ? `${t(
                data.scope === "company"
                  ? "companyUsage.company"
                  : "companyUsage.self",
              )} · ${timezone} (${data.utc_offset})`
            : "—"}
        </Tag>
        <span className={styles.muted} aria-live="polite">
          {data &&
            `${t("companyUsage.updatedAt")} ${formatServerDateTime(
              data.generated_at,
              timezone,
            )} · `}
          {t(
            paused
              ? "companyUsage.paused"
              : refreshing
              ? "companyUsage.refreshing"
              : "companyUsage.refreshHint",
          )}
        </span>
      </div>
      <div className={styles.kpis}>
        {usageMetrics.map((key) => {
          const delta = usageChange(totals[key], before[key]);
          return (
            <div className={styles.kpi} key={key}>
              <div className={styles.kpiLabel}>{t(`companyUsage.${key}`)}</div>
              <div className={styles.kpiValue}>
                {data ? totals[key].toLocaleString() : "—"}
              </div>
              <Tooltip
                title={
                  data && comparisonAvailable
                    ? `${formatServerDateTime(
                        selectedWindow!.previous_start,
                        timezone,
                      )} – ${formatServerDateTime(
                        selectedWindow!.previous_end,
                        timezone,
                      )} · ${t("companyUsage.periodHint")}`
                    : undefined
                }
              >
                <div className={styles.comparison}>
                  {t("companyUsage.vsPrevious")}{" "}
                  {data
                    ? !comparisonAvailable
                      ? t("companyUsage.comparisonUnavailable")
                      : delta === "new"
                      ? t("companyUsage.newUsage")
                      : delta === null
                      ? "—"
                      : `${delta > 0 ? "+" : ""}${delta.toFixed(1)}%`
                    : "—"}
                </div>
              </Tooltip>
            </div>
          );
        })}
      </div>
      {!!warnings.length && (
        <Alert
          type="warning"
          showIcon
          message={t("companyUsage.quotaWarning")}
          description={
            <div className={styles.status}>
              {warnings.map((row) => (
                <div key={row.user_id}>
                  {row.member_name} · {row.used.toLocaleString()} /{" "}
                  {row.quota.toLocaleString()} ·{" "}
                  {t(
                    row.used >= row.quota
                      ? "companyUsage.quotaExceeded"
                      : "companyUsage.quotaNear",
                  )}
                  {data?.can_manage_members && data.management_url && (
                    <Link
                      className={styles.alertLink}
                      to={`${
                        data.management_url
                      }&userSearch=${encodeURIComponent(row.member_name)}`}
                      target={
                        data.management_url.startsWith("/")
                          ? undefined
                          : "_blank"
                      }
                      rel={
                        data.management_url.startsWith("/")
                          ? undefined
                          : "noopener noreferrer"
                      }
                    >
                      {t("companyUsage.manageQuota")}
                    </Link>
                  )}
                </div>
              ))}
              <span>{t("companyUsage.quotaBasis")}</span>
            </div>
          }
        />
      )}
      {data && Array.isArray(data.daily) && Array.isArray(data.calendar) && (
        <CompanyUsageTrend
          rows={filterCompanyRows(data.daily || [], member, model)}
          calendar={data.calendar || []}
          day={day}
          onDay={setDay}
        />
      )}
      <div className={styles.sectionHeading}>
        <Segmented
          name="company-usage-view"
          aria-label={t("companyUsage.view")}
          value={view}
          onChange={(value) => setView(value as CompanyUsageView)}
          options={(["detail", "member", "model"] as const).map((value) => ({
            value,
            label: t(`companyUsage.views.${value}`),
          }))}
        />
        {day && (
          <Tag closable onClose={() => setDay(undefined)}>
            {t("companyUsage.focusDay")} · {day}
          </Tag>
        )}
        <Tooltip title={t("companyUsage.growthRule")}>
          <span className={styles.muted}>{t("companyUsage.growthHint")}</span>
        </Tooltip>
      </div>
      <Table<UsageDisplayRow>
        className={styles.table}
        size="small"
        rowKey="key"
        dataSource={displayed}
        loading={loading}
        scroll={{ x: 1120 }}
        pagination={{
          current: Math.min(
            page,
            Math.max(1, Math.ceil(displayed.length / 20)),
          ),
          pageSize: 20,
          showSizeChanger: false,
          onChange: setPage,
        }}
        columns={[
          ...(view !== "model"
            ? [
                {
                  title: t("companyUsage.member"),
                  dataIndex: "member_name",
                  width: 140,
                  ellipsis: true,
                  render: (name: string) =>
                    data?.can_manage_members && data.management_url ? (
                      <Link
                        to={`${
                          data.management_url
                        }&userSearch=${encodeURIComponent(name)}`}
                        target={
                          data.management_url.startsWith("/")
                            ? undefined
                            : "_blank"
                        }
                        rel={
                          data.management_url.startsWith("/")
                            ? undefined
                            : "noopener noreferrer"
                        }
                      >
                        {name}
                      </Link>
                    ) : (
                      name
                    ),
                },
              ]
            : []),
          ...(view !== "member"
            ? [
                {
                  title: t("companyUsage.model"),
                  dataIndex: "model",
                  width: 190,
                  ellipsis: true,
                },
              ]
            : []),
          ...usageMetrics.map((key) => ({
            title: t(`companyUsage.${key}`),
            dataIndex: key,
            width: 130,
            align: "right" as const,
            className: styles.nowrap,
            render: (value: number) => value.toLocaleString(),
            sorter: (a: UsageDisplayRow, b: UsageDisplayRow) => a[key] - b[key],
          })),
          {
            title: t("companyUsage.share"),
            width: 150,
            render: (_, row) => (
              <Tooltip title={t("companyUsage.shareHint")}>
                <Progress
                  className={styles.share}
                  percent={Number(row.share.toFixed(1))}
                  size="small"
                />
              </Tooltip>
            ),
          },
          {
            title: t("companyUsage.accuracy"),
            width: 135,
            render: (_, row) =>
              row.estimated_requests ? (
                <Tooltip title={t("companyUsage.estimateExplanation")}>
                  <button
                    type="button"
                    className={styles.estimate}
                    onClick={() => openEstimates(row)}
                  >
                    {t("companyUsage.estimated", {
                      count: row.estimated_requests,
                    })}
                  </button>
                </Tooltip>
              ) : (
                <Tooltip title={t("companyUsage.historicalAccuracy")}>
                  <Tag color="green">{t("companyUsage.actual")}</Tag>
                </Tooltip>
              ),
          },
          {
            title: t("companyUsage.alerts"),
            width: 135,
            render: (_, row) =>
              growth.has(row.key) ? (
                <Tooltip title={t("companyUsage.growthRule")}>
                  {view === "model" ? (
                    <button
                      type="button"
                      className={styles.estimate}
                      onClick={() => {
                        setModel(row.model);
                        setView("member");
                      }}
                    >
                      {t("companyUsage.growthMembers")}
                    </button>
                  ) : (
                    <Tag color="orange">
                      {t("companyUsage.growth", { name: labelFor(row) })}
                    </Tag>
                  )}
                </Tooltip>
              ) : (
                "—"
              ),
          },
        ]}
      />
      {data && (
        <div className={styles.muted}>
          {formatServerDateTime(selectedWindow!.range_start, timezone)} –{" "}
          {formatServerDateTime(selectedWindow!.range_end, timezone)} ·{" "}
          {t("companyUsage.endExclusive")} · {t("companyUsage.exportBasis")}
        </div>
      )}
      <CompanyUsageEstimates
        query={estimateQuery}
        timezone={timezone}
        onClose={() => setEstimateQuery(null)}
      />
    </div>
  );
}
