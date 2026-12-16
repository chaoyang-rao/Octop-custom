import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { Pagination } from "antd";
import { ArrowDownUp, ChevronRight, CircleAlert } from "lucide-react";
import type { BoardCell, BoardPoint, BoardTable } from "../../api/types/boards";
import type { WidgetBlock, WidgetSpec } from "../../api/types/boardWidget";
import styles from "./GeneratedWidget.module.less";

const ns = "boards.widget.";
const signs = { gt: ">", gte: "≥", lt: "<", lte: "≤", eq: "=" };
const pageSize = 10;

type Props = {
  spec: WidgetSpec;
  table: BoardTable;
  onPoint?: (point: BoardPoint) => void;
};

type Entry = {
  label: BoardCell;
  value: number | null;
  cells?: BoardCell[];
  unit?: string;
};

function entries(table: BoardTable, block: WidgetBlock): Entry[] | null {
  const measure = table.columns.indexOf(block.value);
  const dimension = block.label ? table.columns.indexOf(block.label) : -1;
  if (measure < 0 || (block.label && dimension < 0)) return null;
  const unitIndex = table.columns.findIndex((k) => /^(?:单位|unit)$/i.test(k));
  const result: Entry[] = [];
  const groups = new Map<BoardCell, Entry>();
  for (const cells of table.rows) {
    const label = cells[dimension] ?? null;
    const raw = cells[measure];
    const value =
      block.aggregate === "count" ? Number(raw != null) : raw ?? null;
    if (
      value !== null &&
      (typeof value !== "number" || !Number.isFinite(value))
    )
      return null;
    const unit =
      block.aggregate === "count" ? "" : String(cells[unitIndex] ?? "");
    if (block.aggregate === "none") {
      result.push({ label, value, cells, unit });
      continue;
    }
    let group = groups.get(label);
    if (!group) {
      group = { label, value: null, unit };
      groups.set(label, group);
    }
    if (value == null) continue;
    if (group.unit !== unit) return null;
    if (group.value == null) group.value = value;
    else if (block.aggregate === "min")
      group.value = Math.min(group.value, value);
    else if (block.aggregate === "max")
      group.value = Math.max(group.value, value);
    else group.value += value;
  }
  return block.aggregate === "none" ? result : [...groups.values()];
}

function matches(rule: WidgetBlock["highlight"], value: number | null) {
  if (!rule || value == null) return false;
  switch (rule.op) {
    case "gt":
      return value > rule.value;
    case "gte":
      return value >= rule.value;
    case "lt":
      return value < rule.value;
    case "lte":
      return value <= rule.value;
    case "eq":
      return value === rule.value;
  }
}

function Module({
  table,
  block,
  onPoint,
}: Omit<Props, "spec"> & { block: WidgetBlock }) {
  const { t, i18n } = useTranslation();
  const [reverse, setReverse] = useState(false);
  const [page, setPage] = useState(1);
  const { kind, highlight, target, aggregate } = block;
  const order = reverse
    ? block.order === "asc"
      ? "desc"
      : "asc"
    : block.order;
  const data = useMemo(() => {
    const items = entries(table, block);
    if (!items) return null;
    // A common scale or threshold would wrongly compare units, money and rates.
    if (
      (target ||
        highlight ||
        kind === "rank" ||
        kind === "meter" ||
        order !== "source") &&
      new Set(
        items.filter((item) => item.value != null).map((item) => item.unit),
      ).size > 1
    )
      return null;
    let lo = 0,
      hi = target ?? 0;
    for (const item of items) {
      if (item.value == null) continue;
      lo = Math.min(lo, item.value);
      if (!target) hi = Math.max(hi, item.value);
    }
    if (order === "asc" || order === "desc")
      items.sort((a, b) => {
        if (a.value == null) return b.value == null ? 0 : 1;
        if (b.value == null) return -1;
        return order === "asc" ? a.value - b.value : b.value - a.value;
      });
    return { items, lo, range: hi - lo || 1 };
  }, [table, block, order, target, highlight, kind]);
  const format = (value: number) =>
    value.toLocaleString(i18n.language, { maximumSignificantDigits: 15 });
  if (!data)
    return (
      <div role="status" className={styles.message}>
        {t(ns + "incompatible")}
      </div>
    );
  if (!data.items.length)
    return (
      <div role="status" className={styles.message}>
        {t(ns + "empty")}
      </div>
    );
  const current = Math.min(page, Math.ceil(data.items.length / pageSize));
  const start = (current - 1) * pageSize;
  const title =
    aggregate === "none"
      ? block.value
      : t(ns + aggregate, { field: block.value });
  const bar = kind === "meter" || kind === "rank";
  return (
    <section
      className={styles.module}
      data-color={block.color}
      aria-label={title}
    >
      <div className={styles.head}>
        <strong>{title}</strong>
        {target != null && (
          <span>{t(ns + "target", { value: format(target) })}</span>
        )}
        {highlight && (
          <span className={styles.rule} data-color={highlight.color}>
            {signs[highlight.op]} {format(highlight.value)}
          </span>
        )}
        {kind === "rank" && (
          <button
            type="button"
            className={styles.toggle}
            onClick={() => {
              setReverse(!reverse);
              setPage(1);
            }}
          >
            <ArrowDownUp size={13} aria-hidden />
            {t(ns + order)}
          </button>
        )}
      </div>
      <div className={styles.points} data-kind={kind}>
        {data.items
          .slice(start, start + pageSize)
          .map(({ cells, label, value, unit }, i) => {
            const flagged = matches(highlight, value);
            const name =
              label != null
                ? String(label)
                : block.label
                ? "—"
                : data.items.length > 1
                ? t(ns + "row", { n: start + i + 1 })
                : "";
            const body = (
              <>
                {kind === "rank" && (
                  <span className={styles.ordinal}>{start + i + 1}</span>
                )}
                {kind === "signal" && <i className={styles.dot} />}
                {name && <span className={styles.name}>{name}</span>}
                <strong>{value == null ? "—" : format(value) + unit}</strong>
                {flagged && (
                  <CircleAlert size={14} aria-label={t(ns + "matched")} />
                )}
                {bar && (
                  <div className={styles.track}>
                    {value != null && (
                      <i
                        style={{
                          width:
                            Math.min(1, Math.abs(value) / data.range) * 100 +
                            "%",
                          marginInlineStart:
                            ((Math.min(value, 0) - data.lo) / data.range) *
                              100 +
                            "%",
                        }}
                      />
                    )}
                  </div>
                )}
                {kind === "flow" &&
                  i + 1 < Math.min(data.items.length - start, pageSize) && (
                    <ChevronRight
                      className={styles.arrow}
                      size={16}
                      aria-hidden
                    />
                  )}
              </>
            );
            const attrs = {
              "data-color": flagged ? highlight?.color : undefined,
              "data-missing": value === null,
              className: styles.item,
            };
            return onPoint && value !== null ? (
              <button
                type="button"
                {...attrs}
                key={start + i}
                onClick={() =>
                  onPoint({
                    field: title,
                    value,
                    row: cells
                      ? Object.fromEntries(
                          table.columns.map((k, j) => [k, cells[j] ?? null]),
                        )
                      : block.label
                      ? { [block.label]: label }
                      : {},
                    source: table.source,
                    scope: table.scope,
                  })
                }
              >
                {body}
              </button>
            ) : (
              <div {...attrs} key={start + i}>
                {body}
              </div>
            );
          })}
      </div>
      {data.items.length > pageSize && (
        <Pagination
          className={styles.pager}
          simple
          size="small"
          current={current}
          onChange={setPage}
          pageSize={pageSize}
          showSizeChanger={false}
          total={data.items.length}
        />
      )}
    </section>
  );
}

export default function GeneratedWidget({ spec, table, onPoint }: Props) {
  const { t } = useTranslation();
  if (
    !Array.isArray(spec?.blocks) ||
    !spec.blocks.length ||
    spec.blocks.some(
      (block) =>
        !block ||
        typeof block.value !== "string" ||
        !["flow", "rank", "signal", "meter", "summary"].includes(block.kind),
    ) ||
    new Set(table.columns).size !== table.columns.length
  )
    return (
      <div className={styles.message} role="status">
        {t(ns + "incompatible")}
      </div>
    );
  return (
    <div className={styles.widget}>
      <div className={styles.layout} data-layout={spec.layout}>
        {spec.blocks.map((block, i) => (
          <Module key={i} table={table} block={block} onPoint={onPoint} />
        ))}
      </div>
    </div>
  );
}
