import { Popover, Skeleton, Tooltip } from "antd";
import {
  ArrowDownRight,
  ArrowUpRight,
  CircleAlert,
  Info,
  Minus,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import DynamicData, { BoardLine } from "./DynamicData";
import { pointHandlers } from "./useBoardFilters";
import { metricLabel, sourceLabel } from "./model";
import {
  metricSources,
  type BoardCard,
  type BoardPoint,
  type DynamicCard,
  type Metric,
  type SourceData,
  type SourceId,
} from "./types";
import styles from "./index.module.less";
import interaction from "./BoardFilters.module.less";

const labels = "boards.page.";

export function cardTitle(card: BoardCard, fallback: string) {
  if (card.title) return card.title;
  if (!card.metrics.length) return fallback;
  if (card.metrics.length === 1) return metricLabel(card.metrics[0]);
  const sources = new Set(card.metrics.map((id) => metricSources[id]));
  return sources.size === 1
    ? sourceLabel(metricSources[card.metrics[0]])
    : fallback;
}

function MetricValues({
  metrics,
  type,
  source,
  onPoint,
  expanded,
  chartHeight,
}: {
  metrics: Metric[];
  source: SourceData;
  onPoint?: (point: BoardPoint) => void;
  type: BoardCard["type"];
  expanded?: boolean;
  chartHeight?: number;
}) {
  const { t, i18n } = useTranslation();
  function format(value: number | null, unit: string) {
    if (value == null) return "—";
    const decimals = unit === "%" ? 2 : 0;
    if (i18n.language.startsWith("en")) {
      const englishUnits: Record<string, string> = {
        台: " units",
        件: " items",
        单: " orders",
        元: " CNY",
      };
      unit = englishUnits[unit] ?? unit;
    }
    return (
      value.toLocaleString(i18n.language, {
        minimumFractionDigits: decimals,
        maximumFractionDigits: 2,
      }) + unit
    );
  }
  function select(
    m: Metric,
    part: "current" | "previous" | "change",
    value: number | null,
  ) {
    if (!onPoint || value === null) return;
    const field = metricLabel(m.id) + " · " + t(labels + part);
    return () =>
      onPoint({
        field,
        value,
        metric: m.id,
        source: sourceLabel(source.source),
        scope: part === "previous" ? source.comparison : source.period,
        row: {
          [t(labels + "metric")]: metricLabel(m.id),
          [t(labels + "current")]: m.value,
          [t(labels + "previous")]: m.previous,
          [t(labels + "unit")]: m.unit,
          [t(labels + "period")]: source.period,
          [t(labels + "comparison")]: source.comparison,
        },
      });
  }
  function click(
    m: Metric,
    part: "current" | "previous" | "change",
    value: number | null,
  ) {
    const unit =
      part === "change" && m.unit === "%" ? t(labels + "points") : m.unit;
    return pointHandlers(
      select(m, part, value),
      [
        t("boards.filters.ask"),
        metricLabel(m.id),
        t(labels + part),
        format(value, unit),
      ].join(" "),
    );
  }
  function delta(metric: Metric) {
    const { value, previous, unit } = metric;
    if (value == null || previous == null) return "—";
    const diff = Math.round((value - previous) * 100) / 100 || 0;
    const trend = diff > 0 ? "up" : diff < 0 ? "down" : "flat";
    const Icon =
      trend === "up" ? ArrowUpRight : trend === "down" ? ArrowDownRight : Minus;
    return (
      <span
        className={styles.delta}
        data-trend={trend}
        {...click(metric, "change", diff)}
      >
        <Icon size={12} aria-hidden="true" />
        <span>
          {diff > 0 ? "+" : ""}
          {format(diff, unit === "%" ? t(labels + "points") : unit)}
        </span>
      </span>
    );
  }

  if (type === "table")
    return (
      <div className={styles.tableWrap}>
        <table>
          <thead>
            <tr>
              {["metric", "current", "previous", "change"].map((key) => (
                <th key={key}>{t(labels + key)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {metrics.map((m) => (
              <tr key={m.id}>
                <th scope="row">{metricLabel(m.id)}</th>
                <td>
                  <strong {...click(m, "current", m.value)}>
                    {format(m.value, m.unit)}
                  </strong>
                </td>
                <td>
                  <span {...click(m, "previous", m.previous)}>
                    {format(m.previous, m.unit)}
                  </span>
                </td>
                <td>{delta(m)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );

  if (type === "line")
    return (
      <div className={styles.queryBars}>
        {metrics.map((m) => (
          <BoardLine
            key={m.id}
            title={metricLabel(m.id)}
            points={[
              { label: t(labels + "previous"), value: m.previous },
              { label: t(labels + "current"), value: m.value },
            ]}
            bottom={Math.min(0, m.previous ?? 0, m.value ?? 0)}
            top={Math.max(0, m.previous ?? 0, m.value ?? 0)}
            format={(value) => format(value, m.unit)}
            height={chartHeight ?? (expanded ? 320 : 172)}
            onPick={
              onPoint
                ? (i) =>
                    select(
                      m,
                      i ? "current" : "previous",
                      i ? m.value : m.previous,
                    )?.()
                : undefined
            }
          />
        ))}
      </div>
    );

  if (type === "bar")
    return (
      <div className={styles.bars}>
        <div className={styles.legend}>
          <span>{t(labels + "current")}</span>
          <span>{t(labels + "previous")}</span>
          <Tooltip title={t(labels + "scale")}>
            <Info size={13} tabIndex={0} aria-label={t(labels + "scale")} />
          </Tooltip>
        </div>
        {metrics.map((m) => {
          const values = [m.value, m.previous];
          const scale = metrics
            .filter((row) => row.unit === m.unit)
            .flatMap((row) => [row.value, row.previous]);
          const extent = Math.max(...scale.map((v) => Math.abs(v ?? 0))) || 1;
          const negative = scale.some((v) => v != null && v < 0);
          const mixed = negative && scale.some((v) => v != null && v > 0);
          const origin = mixed ? 50 : negative ? 100 : 0;
          return (
            <div key={m.id} className={styles.series}>
              {metrics.length > 1 && <strong>{metricLabel(m.id)}</strong>}
              {values.map((v, index) => {
                const length = (Math.abs(v ?? 0) / extent) * (mixed ? 50 : 100);
                return (
                  <div
                    key={index}
                    className={[styles.plot, interaction.plot].join(" ")}
                    aria-label={t(labels + (index ? "previous" : "current"))}
                    {...click(m, index ? "previous" : "current", v)}
                  >
                    <div className={styles.track}>
                      {v != null && (
                        <i
                          style={{
                            width: length + "%",
                            marginInlineStart:
                              (v < 0 ? origin - length : origin) + "%",
                          }}
                        />
                      )}
                    </div>
                    <span>{format(v, m.unit)}</span>
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    );

  return metrics.map((m) => (
    <div className={styles.kpi} key={m.id}>
      {metrics.length > 1 && (
        <span className={styles.kpiLabel}>{metricLabel(m.id)}</span>
      )}
      <strong {...click(m, "current", m.value)}>
        {format(m.value, m.unit)}
      </strong>
      <div className={styles.kpiMeta}>
        <span {...click(m, "previous", m.previous)}>
          {t(labels + "previous")} {format(m.previous, m.unit)}
        </span>
        {delta(m)}
      </div>
    </div>
  ));
}

function SourceFooter({
  id,
  source,
  timeZone,
  missing,
}: {
  id: SourceId;
  source?: SourceData;
  timeZone: string;
  missing: boolean;
}) {
  const { t } = useTranslation();
  const warning =
    missing || source?.status !== "available" || source.warnings.length > 0;
  const info = (
    <div className={styles.details}>
      {source?.period && (
        <div>
          {t(labels + "period")} {source.period}
        </div>
      )}
      {source?.comparison && (
        <div>
          {t(labels + "comparison")} {source.comparison}
        </div>
      )}
      {source?.fetched_at && (
        <div>
          {t(labels + "updated")}{" "}
          {formatServerIsoDateTime(source.fetched_at, timeZone)} ({timeZone})
        </div>
      )}
      {source?.warnings.map((text, i) => <div key={i}>{text}</div>)}
      {!source && t(labels + "noData")}
    </div>
  );
  return (
    <Popover
      trigger={["click", "hover"]}
      content={info}
      title={sourceLabel(id)}
      placement="topLeft"
    >
      <button
        type="button"
        className={styles.source}
        title={t(labels + (warning ? "warning" : "sourceInfo"))}
      >
        {warning ? (
          <CircleAlert size={13} color="var(--fn-color-warning-text)" />
        ) : (
          <Info size={13} />
        )}
        <span>{sourceLabel(id)}</span>
        {source?.period && (
          <span>
            {source.period.replace(
              /^(\d{4})-(\d\d-\d\d) – \1-(\d\d-\d\d)$/,
              "$2 – $3",
            )}
          </span>
        )}
        {!missing && source?.status === "partial" && (
          <span>{t(labels + "coverage")}</span>
        )}
        {missing && source?.status !== "unavailable" && (
          <span>{t(labels + "missing")}</span>
        )}
      </button>
    </Popover>
  );
}

export default function BoardData({
  card,
  data,
  loading,
  query,
  onExpanded,
  onPoint,
  timeZone,
  expanded,
  chartHeight,
}: {
  card: BoardCard;
  data: SourceData[];
  query?: DynamicCard | string;
  onExpanded: (next: DynamicCard) => void;
  onPoint?: (point: BoardPoint) => void;
  loading: boolean;
  timeZone: string;
  expanded?: boolean;
  chartHeight?: number;
}) {
  const { t } = useTranslation();
  if (card.type === "note")
    return <div className={styles.note}>{card.note}</div>;
  if (loading)
    return (
      <Skeleton
        active
        title={false}
        paragraph={{ rows: 2, width: ["54%", "80%"] }}
      />
    );
  if (card.recipe)
    return !query || typeof query === "string" ? (
      <div className={styles.noData}>
        {query || t("boards.dynamic.unavailable")}
      </div>
    ) : (
      <DynamicData
        onExpanded={onExpanded}
        onPoint={onPoint}
        type={card.type}
        data={query}
        timeZone={timeZone}
        expanded={expanded}
        chartHeight={chartHeight}
      />
    );
  const sources = [...new Set(card.metrics.map((id) => metricSources[id]))];
  return sources.map((id) => {
    const source = data.find((row) => row.source === id);
    const metrics = card.metrics
      .filter((key) => metricSources[key] === id)
      .map(
        (key) =>
          source?.metrics.find((m) => m.id === key) ?? {
            id: key,
            value: null,
            previous: null,
            unit: "",
          },
      );
    const unavailable = !source || source.status === "unavailable";
    return (
      <div key={id} className={styles.group}>
        {unavailable ? (
          <div className={styles.noData}>
            {source?.warnings[0] || t(labels + "noData")}
          </div>
        ) : (
          <MetricValues
            metrics={metrics}
            type={card.type}
            source={source}
            onPoint={onPoint}
            expanded={expanded}
            chartHeight={chartHeight}
          />
        )}
        <SourceFooter
          id={id}
          source={source}
          timeZone={timeZone}
          missing={metrics.some((m) => m.value == null || m.previous == null)}
        />
      </div>
    );
  });
}
