import { Button, Pagination } from "antd";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { refreshBoardCard } from "../../api/modules/boards";
import { parseApiError } from "../../utils/apiError";
import { Database } from "lucide-react";
import {
  type DotItemDotProps,
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { useTranslation } from "react-i18next";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import { pointHandlers } from "./useBoardFilters";
import type { BoardCard, BoardPoint, DynamicCard } from "./types";
import styles from "./index.module.less";

const labels = "boards.dynamic.";
type Cell = DynamicCard["rows"][number][number];

/** One unit per chart. Keep the vertical scale stable while paging through a series. */
export function BoardLine({
  title,
  points,
  bottom,
  top,
  format,
  onPick,
  height = 172,
}: {
  title: string;
  points: { label: string; value: number | null }[];
  bottom: number;
  top: number;
  format: (value: number | null) => string;
  onPick?: (index: number) => void;
  height?: number;
}) {
  const { t, i18n } = useTranslation();
  const strokeColor = "var(--card-accent, var(--fn-color-brand))";
  const tick = { fill: "var(--fn-text-secondary)", fontSize: 11 };
  const compact = new Intl.NumberFormat(i18n.language, {
    notation: "compact",
    maximumFractionDigits: 2,
  });
  const radius = points.length > 25 ? 1.5 : 3;
  function dot({ index, cx, cy }: DotItemDotProps) {
    const point = points[index];
    if (point?.value == null || cx == null || cy == null) return null;
    return (
      <g
        {...pointHandlers(
          () => onPick?.(index),
          [
            t("boards.filters.ask"),
            title,
            point.label,
            format(point.value),
          ].join(" "),
        )}
      >
        <circle cx={cx} cy={cy} r={8} fill="transparent" />
        <circle
          className="recharts-line-dot"
          cx={cx}
          cy={cy}
          r={radius}
          stroke={strokeColor}
          strokeWidth={2.2}
          fill="var(--fn-bg-elevated)"
        />
      </g>
    );
  }
  return (
    <div className={styles.line}>
      {title && <strong>{title}</strong>}
      <ResponsiveContainer width="100%" height={height}>
        <ComposedChart
          data={points}
          accessibilityLayer
          title={title || t("boards.page.line")}
          margin={{ top: 10, right: 22, left: 0, bottom: 0 }}
        >
          <CartesianGrid
            vertical={false}
            stroke="var(--fn-border-primary)"
            strokeDasharray="3 3"
          />
          <XAxis
            dataKey="label"
            interval="preserveStartEnd"
            minTickGap={15}
            tick={tick}
            tickLine={false}
            axisLine={false}
            tickFormatter={(value: string) =>
              value.replace(/^\d{4}-(\d\d-\d\d)$/, "$1")
            }
          />
          <YAxis
            domain={bottom === top ? [-1, 1] : [bottom, top]}
            width="auto"
            tick={tick}
            tickCount={4}
            tickFormatter={compact.format}
            tickLine={false}
            axisLine={false}
          />
          <ReferenceLine y={0} stroke="var(--fn-border-strong)" />
          <Tooltip
            isAnimationActive={false}
            filterNull={false}
            formatter={(value) =>
              format(typeof value === "number" ? value : null)
            }
            contentStyle={{
              background: "var(--fn-bg-elevated)",
              borderColor: "var(--fn-border-primary)",
              borderRadius: 10,
              boxShadow: "var(--fn-shadow-md)",
              padding: "6px 10px",
              fontSize: 12,
              whiteSpace: "normal",
              maxWidth: 210,
            }}
          />
          <Area
            type="linear"
            dataKey="value"
            stroke="none"
            fill={strokeColor}
            fillOpacity={0.14}
            connectNulls={false}
            isAnimationActive={false}
            dot={false}
            activeDot={false}
            tooltipType="none"
          />
          <Line
            name={title || t("boards.page.metric")}
            dataKey="value"
            type="linear"
            connectNulls={false}
            isAnimationActive={false}
            stroke={strokeColor}
            strokeWidth={2.25}
            activeDot={!onPick}
            dot={
              onPick
                ? dot
                : {
                    r: radius,
                    stroke: strokeColor,
                    strokeWidth: 2,
                    fill: "var(--fn-bg-elevated)",
                  }
            }
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}

const DataRows = memo(function DataRows({
  data,
  start,
  end,
  type,
  onPoint,
  expanded,
  chartHeight,
}: {
  data: DynamicCard;
  start: number;
  end: number;
  onPoint?: (point: BoardPoint) => void;
  type: BoardCard["type"];
  expanded?: boolean;
  chartHeight?: number;
}) {
  const { t, i18n } = useTranslation();
  const format = (v: Cell) =>
    typeof v === "number"
      ? v.toLocaleString(i18n.language, { maximumSignificantDigits: 15 })
      : v ?? "—";
  const { columns } = data;
  const rows = data.rows.slice(start, end);
  // Derive roles and chart domains from the entire result so axes don't change on the last page.
  const numeric = useMemo(() => {
    const series: { index: number; bottom: number; top: number }[] = [];
    if (type === "table") return series;
    columns.forEach((_, index) => {
      if (index === 0 && columns.length > 1 && data.rows.length > 1) return;
      let bottom = 0,
        top = 0,
        found = false;
      for (const row of data.rows) {
        const value = row[index];
        if (value == null) continue;
        if (typeof value !== "number") return;
        found = true;
        bottom = Math.min(bottom, value);
        top = Math.max(top, value);
      }
      if (found) series.push({ index, bottom, top });
    });
    return series;
  }, [columns, data.rows, type]);
  if (!rows.length)
    return <span className={styles.noData}>{t(labels + "empty")}</span>;
  const values = numeric.map((series) => series.index);
  const dimensions = columns
    .map((_, i) => i)
    .filter((i) => !values.includes(i));
  const label = (row: Cell[]) =>
    dimensions.map((i) => format(row[i])).join(" · ");

  function select(row: Cell[], col: number) {
    onPoint?.({
      field: columns[col],
      value: row[col],
      source: data.source,
      scope: data.scope,
      row: Object.fromEntries(columns.map((key, i) => [key, row[i]])),
    });
  }
  function click(row: Cell[], col: number) {
    if (!onPoint || row[col] == null) return {};
    return pointHandlers(
      () => select(row, col),
      [t("boards.filters.ask"), columns[col], format(row[col])].join(" "),
    );
  }
  if (type === "kpi" && values.length) {
    return (
      <div key={start} className={styles.queryKpis}>
        {rows.map((row, i) => (
          <div key={i}>
            {dimensions.length > 0 && <strong>{label(row)}</strong>}
            {values.map((j) => (
              <div key={j} className={styles.kpi}>
                <span>{columns[j]}</span>
                <strong {...click(row, j)}>{format(row[j])}</strong>
              </div>
            ))}
          </div>
        ))}
      </div>
    );
  }

  if ((type === "bar" || type === "line") && values.length) {
    const transpose = data.rows.length === 1 && values.length > 1;
    const series = transpose
      ? [
          {
            title: label(rows[0]),
            bottom: Math.min(...numeric.map((v) => v.bottom)),
            top: Math.max(...numeric.map((v) => v.top)),
            points: values.map((i) => ({
              label: columns[i],
              value: rows[0][i] as number | null,
            })),
          },
        ]
      : numeric.map(({ index: j, bottom, top }) => ({
          bottom,
          top,
          title: columns[j],
          points: rows.map((row, i) => ({
            label: label(row) || String(start + i + 1),
            value: row[j] as number | null,
          })),
        }));
    return (
      <div key={start} className={styles.queryBars}>
        {series.map(({ title, points, bottom, top }, j) => {
          if (type === "line")
            return (
              <BoardLine
                key={j}
                title={title}
                points={points}
                bottom={bottom}
                top={top}
                format={format}
                height={chartHeight ?? (expanded ? 340 : 172)}
                onPick={
                  onPoint
                    ? (i) =>
                        select(
                          rows[transpose ? 0 : i],
                          values[transpose ? i : j],
                        )
                    : undefined
                }
              />
            );
          const range = top - bottom || 1;
          return (
            <div className={styles.series} key={j}>
              {title && <strong>{title}</strong>}
              {points.map(({ label, value }, i) => (
                <div
                  key={i}
                  className={styles.barRow}
                  {...click(rows[transpose ? 0 : i], values[transpose ? i : j])}
                >
                  {label && <span>{label}</span>}
                  <div className={styles.track}>
                    {value != null && (
                      <i
                        style={{
                          width: (Math.abs(value) / range) * 100 + "%",
                          marginInlineStart:
                            ((Math.min(0, value) - bottom) / range) * 100 + "%",
                        }}
                      />
                    )}
                  </div>
                  <strong>{format(value)}</strong>
                </div>
              ))}
            </div>
          );
        })}
        {series.length > 1 && <small>{t(labels + "seriesScale")}</small>}
      </div>
    );
  }
  return (
    <>
      {(type === "line" || type === "bar") && (
        <span className={styles.noData}>{t(labels + "fallback")}</span>
      )}
      <div key={start} className={styles.queryTable}>
        <table>
          <thead>
            <tr>
              {columns.map((name, i) => (
                <th scope="col" key={i}>
                  {name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={i}>
                {columns.map((_, j) => (
                  <td key={j}>
                    <span {...click(row, j)}>{format(row[j])}</span>
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
});

export default function DynamicData({
  data,
  type,
  timeZone,
  onExpanded,
  onPoint,
  expanded,
  chartHeight,
}: {
  data: DynamicCard;
  type: BoardCard["type"];
  timeZone: string;
  onExpanded: (next: DynamicCard) => void;
  onPoint?: (point: BoardPoint) => void;
  expanded?: boolean;
  chartHeight?: number;
}) {
  const { t } = useTranslation();
  const [size, setSize] = useState(expanded ? 50 : type === "table" ? 20 : 10);
  const [page, setPage] = useState(1);
  const total = data.rows.length;
  const current = Math.min(page, Math.ceil(total / size)) || 1;
  const start = (current - 1) * size;
  const end = Math.min(start + size, total);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const running = useRef<AbortController>();
  const apply = useRef(onExpanded);
  useEffect(() => {
    apply.current = onExpanded;
  }, [onExpanded]);
  useEffect(() => () => running.current?.abort(), []);
  async function expand() {
    const controller = new AbortController();
    running.current = controller;
    setLoading(true);
    setError("");
    try {
      const next = await refreshBoardCard(data.recipe, controller.signal, true);
      if (!controller.signal.aborted) {
        apply.current(next);
        setPage(1);
      }
    } catch (e) {
      if (!controller.signal.aborted)
        setError(parseApiError(e)?.message || t(labels + "unavailable"));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }
  return (
    <div className={styles.group}>
      {data.scope && (
        <span className={styles.scope} aria-label={t(labels + "scope")}>
          {data.scope}
        </span>
      )}
      {loading ? (
        <span className={styles.noData}>{t("boards.page.refreshing")}</span>
      ) : error ? (
        <span role="alert" className={styles.partial}>
          {error}
        </span>
      ) : (
        <>
          <DataRows
            data={data}
            start={start}
            end={end}
            type={type}
            onPoint={onPoint}
            expanded={expanded}
            chartHeight={chartHeight}
          />
          {total > 1 && (
            <div className={styles.pager}>
              <span>
                {t(labels + "rowRange", { first: start + 1, last: end, total })}
              </span>
              {total > 10 && (
                <>
                  <select
                    aria-label={t(labels + "perPage")}
                    value={size}
                    onChange={(event) => {
                      setSize(Number(event.target.value));
                      setPage(1);
                    }}
                  >
                    {[10, 20, 50, 100].map((n) => (
                      <option key={n} value={n}>
                        {t(labels + "size", { size: n })}
                      </option>
                    ))}
                  </select>
                  <Pagination
                    aria-label={t(labels + "pages")}
                    simple
                    size="small"
                    showSizeChanger={false}
                    total={total}
                    pageSize={size}
                    current={current}
                    onChange={setPage}
                  />
                </>
              )}
            </div>
          )}
        </>
      )}
      {data.truncated && (
        <div className={styles.partial}>
          {!error && t(labels + "truncated")}
          <Button size="small" loading={loading} onClick={() => void expand()}>
            {t(labels + "allRows")}
          </Button>
        </div>
      )}
      <div className={styles.querySource}>
        <span>
          <Database size={12} />
          {data.source}
        </span>
        <code aria-label={t(labels + "tool")}>{data.tool}</code>
        <time dateTime={data.fetched_at} title={timeZone}>
          {t("boards.page.updated")}{" "}
          {formatServerIsoDateTime(data.fetched_at, timeZone)}
        </time>
      </div>
    </div>
  );
}
