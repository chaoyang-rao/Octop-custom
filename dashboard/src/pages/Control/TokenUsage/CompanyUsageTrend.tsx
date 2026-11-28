import { useTranslation } from "react-i18next";
import {
  AreaChart,
  Area,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Button, Segmented, Select } from "antd";
import { useState } from "react";
import { usageTotals } from "./companyUsageData";
import type { CompanyUsageDay } from "../../../api/modules/companyUsage";
import styles from "./CompanyModelUsage.module.less";

export default function CompanyUsageTrend({
  rows,
  calendar,
  day,
  onDay,
}: {
  rows: CompanyUsageDay[];
  calendar: string[];
  day?: string;
  onDay: (day?: string) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [metric, setMetric] = useState("total_tokens");
  const series = calendar.map((date) => ({
    day: date,
    ...usageTotals(rows.filter((row) => row.day === date)),
  }));
  return (
    <section className={styles.trend} aria-label={t("companyUsage.trend")}>
      <div className={styles.sectionHeading}>
        <strong>{t("companyUsage.trend")}</strong>
        <Button type="text" onClick={() => setOpen(!open)} aria-expanded={open}>
          {t(open ? "companyUsage.hideTrend" : "companyUsage.showTrend")}
        </Button>
      </div>
      {open && (
        <>
          <div className={styles.toolbar}>
            <Segmented
              name="company-usage-chart-metric"
              aria-label={t("companyUsage.chartMetric")}
              value={metric}
              onChange={setMetric}
              options={["total_tokens", "io", "requests"].map((value) => ({
                value,
                label: t(`companyUsage.${value}`),
              }))}
            />
            <Select
              allowClear
              showSearch
              aria-label={t("companyUsage.focusDay")}
              placeholder={t("companyUsage.allDates")}
              value={day}
              options={calendar.map((value) => ({ value, label: value }))}
              onChange={onDay}
              className={styles.dayFilter}
            />
          </div>
          <div className={styles.chart}>
            <ResponsiveContainer width="100%" height={230}>
              <AreaChart
                data={series}
                accessibilityLayer
                onClick={(point) => {
                  if (typeof point?.activeLabel === "string")
                    onDay(
                      day === point.activeLabel ? undefined : point.activeLabel,
                    );
                }}
                margin={{ top: 10, right: 12, left: 0, bottom: 0 }}
              >
                <CartesianGrid
                  stroke="var(--usage-border)"
                  strokeDasharray="3 3"
                  vertical={false}
                />
                <XAxis
                  dataKey="day"
                  minTickGap={36}
                  tick={{ fontSize: 12, fill: "var(--usage-muted)" }}
                  tickFormatter={(value: string) => value.slice(5)}
                />
                <YAxis
                  width={76}
                  tick={{ fontSize: 12, fill: "var(--usage-muted)" }}
                  tickFormatter={(value: number) =>
                    Intl.NumberFormat(undefined, {
                      notation: "compact",
                      maximumFractionDigits: 1,
                    }).format(value)
                  }
                />
                <Tooltip
                  formatter={(value, name) => [
                    Number(value ?? 0).toLocaleString(),
                    t(`companyUsage.${name}`),
                  ]}
                  contentStyle={{
                    background: "var(--usage-surface)",
                    borderColor: "var(--usage-border)",
                    color: "var(--usage-text)",
                  }}
                />
                {metric === "io" && (
                  <Legend
                    formatter={(name) => t(`companyUsage.${String(name)}`)}
                    wrapperStyle={{ fontSize: 12 }}
                  />
                )}
                {(metric === "io"
                  ? ["input_tokens", "output_tokens"]
                  : [metric]
                ).map((key, index) => (
                  <Area
                    key={key}
                    type="linear"
                    dataKey={key}
                    stackId={metric === "io" ? "io" : undefined}
                    stroke={index ? "#9878e9" : "var(--usage-primary)"}
                    fill={index ? "#9878e9" : "var(--usage-primary)"}
                    fillOpacity={0.15}
                    isAnimationActive={false}
                  />
                ))}
              </AreaChart>
            </ResponsiveContainer>
          </div>
          <div className={styles.muted}>{t("companyUsage.trendHint")}</div>
        </>
      )}
    </section>
  );
}
