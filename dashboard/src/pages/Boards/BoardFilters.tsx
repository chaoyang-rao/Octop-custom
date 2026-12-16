import { Button, Select, Tooltip } from "antd";
import { Info, ListFilter } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { useBoardFilters } from "./useBoardFilters";
import styles from "./BoardFilters.module.less";

const labels = "boards.filters.";
export default function BoardFilters({
  filters,
}: {
  filters: ReturnType<typeof useBoardFilters>;
}) {
  const { t } = useTranslation();
  const { conditions, options, summary, change } = filters;
  const { start, end, values } = conditions;
  const fields = [
    ...new Set([...options.keys(), ...Object.keys(values)]),
  ].filter((k) => k !== "date");
  const dates = [...(options.get("date") ?? [])].sort();
  const showDate = options.has("date") || start || end;
  if (!fields.length && !showDate) return null;
  return (
    <div
      className={styles.filters}
      role="group"
      aria-label={t(labels + "title")}
    >
      <span className={styles.title}>
        <ListFilter size={14} />
        {t(labels + "title")}
        <Tooltip title={t(labels + "range")}>
          <Info size={13} aria-label={t(labels + "range")} tabIndex={0} />
        </Tooltip>
      </span>
      {showDate && (
        <div className={styles.dates}>
          <input
            type="date"
            aria-label={t(labels + "start")}
            value={start ?? ""}
            min={dates[0]}
            max={end || dates[dates.length - 1]}
            onChange={(event) => {
              const value = event.target.value || undefined;
              change({
                ...conditions,
                start: value,
                end: value && end && end < value ? value : end,
              });
            }}
          />
          <span>–</span>
          <input
            type="date"
            aria-label={t(labels + "end")}
            value={end ?? ""}
            min={start || dates[0]}
            max={dates[dates.length - 1]}
            onChange={(event) => {
              const value = event.target.value || undefined;
              change({
                ...conditions,
                end: value,
                start: value && start && start > value ? value : start,
              });
            }}
          />
          {dates.length > 0 && !start && !end && (
            <span>
              {t(labels + "available", {
                first: dates[0],
                last: dates[dates.length - 1],
              })}
            </span>
          )}
        </div>
      )}
      {fields.map((key) => (
        <Select
          key={key}
          size="small"
          aria-label={filters.label(key)}
          prefix={filters.label(key)}
          className={styles.dimension}
          placeholder={t(labels + "all")}
          allowClear
          showSearch
          options={[...(options.get(key) ?? [])]
            .sort()
            .map((value) => ({ label: value, value }))}
          value={values[key]}
          onChange={(value) => {
            const next = { ...values };
            if (value == null) delete next[key];
            else next[key] = value;
            change({ ...conditions, values: next });
          }}
        />
      ))}
      {filters.unlink && (
        <Button size="small" type="text" onClick={filters.unlink}>
          {t(labels + "unlink")}
        </Button>
      )}
      {summary && (
        <Button size="small" type="link" onClick={filters.clear}>
          {t(labels + "clear")}
        </Button>
      )}
    </div>
  );
}
