import {
  Alert,
  AutoComplete,
  Button,
  Checkbox,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Switch,
} from "antd";
import { BellRing, Calculator } from "lucide-react";
import { PromptIcon } from "./boardIcons";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { boardMonitorsApi } from "../../api/modules/boardMonitors";
import type {
  BoardMonitor,
  MonitorInput,
  MonitorTerm,
} from "../../api/types/boardMonitors";
import { parseApiError } from "../../utils/apiError";
import {
  defaultTerm,
  dimensionValues,
  editMonitor,
  fieldLabel,
  formulaLabel,
  initialMonitor,
  metricUnit,
  type MonitorSource,
} from "./MonitorSources";
import type { Board } from "./types";
import styles from "./MonitorCenter.module.less";

const key = "boards.monitor.";
const aggregates = ["first", "last", "sum", "avg", "max", "min", "count"];
const operators = [
  "value",
  "add",
  "subtract",
  "multiply",
  "divide",
  "percent",
  "change",
];
const comparisons = ["gt", "gte", "lt", "lte"];

function TermFields({
  id,
  term,
  source,
  onChange,
}: {
  id: "left" | "right";
  term: MonitorTerm;
  source: MonitorSource;
  onChange: (next: MonitorTerm) => void;
}) {
  const { t } = useTranslation();
  const columns = source.table?.columns;
  const count = term.agg === "count";
  const options = source.recipe
    ? columns?.map((value) => ({ value, label: value }))
    : source.metrics.flatMap((metric) =>
        [metric, metric + ".previous"].map((value) => ({
          value,
          label: fieldLabel(value, t),
        })),
      );
  return (
    <>
      <Form.Item
        label={t(key + id)}
        htmlFor={id}
        className={source.recipe ? undefined : styles.full}
      >
        {options ? (
          <Select
            id={id}
            showSearch
            optionFilterProp="label"
            options={options}
            value={count ? undefined : term.field || undefined}
            disabled={count || undefined}
            placeholder={count ? t(key + "count") : undefined}
            onChange={(field) => onChange({ ...term, field })}
          />
        ) : (
          <Input
            id={id}
            disabled={count || undefined}
            value={term.field}
            onChange={(e) => onChange({ ...term, field: e.target.value })}
          />
        )}
      </Form.Item>
      {source.recipe && (
        <Form.Item label={t(key + "aggregate")} htmlFor={id + "-agg"}>
          <Select<MonitorTerm["agg"]>
            id={id + "-agg"}
            value={term.agg}
            options={aggregates.map((value) => ({
              value,
              label: t(key + value),
            }))}
            onChange={(agg) =>
              onChange({
                agg,
                field: agg === "count" ? "" : term.field || columns?.[0] || "",
              })
            }
          />
        </Form.Item>
      )}
    </>
  );
}

type Props = {
  board: Board;
  sources: MonitorSource[];
  initialCardId?: string;
  existing?: BoardMonitor;
  onSave: (input: MonitorInput) => Promise<void>;
  onCancel: () => void;
  onChat?: (cardId: string) => void;
};

export default function MonitorEditor({
  board,
  sources,
  initialCardId,
  existing,
  onSave,
  onCancel,
  onChat,
}: Props) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState(() =>
    existing
      ? editMonitor(existing)
      : initialMonitor(
          board,
          sources.find((s) => s.id === initialCardId) ?? sources[0],
        ),
  );
  const [busy, setBusy] = useState<"preview" | "save">();
  const [dirty, setDirty] = useState(false);
  const [result, setResult] = useState<number>();
  const [error, setError] = useState("");
  const source = sources.find(
    (s) =>
      board.id === draft.boardId &&
      s.id === draft.cardId &&
      (s.recipe || "") === (draft.recipe || "") &&
      s.metrics.join(",") === draft.metrics.join(","),
  ) ?? {
    id: draft.cardId,
    title: draft.cardTitle,
    label: draft.cardTitle,
    recipe: draft.recipe,
    metrics: draft.metrics,
    table: undefined,
  };
  const field = draft.filter?.field;
  const values = useMemo(
    () => dimensionValues(source.table, field),
    [source.table, field],
  );
  const notify = draft.comparison !== "none";
  const percent = draft.op === "percent" || draft.op === "change";
  const validTerm = (term: MonitorTerm) =>
    term.agg === "count" ||
    (!!term.field.trim() &&
      (!draft.recipe ||
        !source.table ||
        source.table.columns.includes(term.field)));
  const valid =
    validTerm(draft.left) &&
    (draft.op === "value" || (!!draft.right && validTerm(draft.right))) &&
    (!draft.filter ||
      (!!field?.trim() &&
        !!draft.filter.value.trim() &&
        draft.filter.value.length <= 2048 &&
        (!source.table || source.table.columns.includes(field)))) &&
    (!notify || (draft.threshold != null && draft.consecutive > 0)) &&
    draft.intervalMinutes > 0;
  const calculation = formulaLabel(draft, t);
  const fallback = (
    !draft.recipe && draft.op === "value" ? calculation : draft.cardTitle
  ).slice(0, 120);

  function change(fields: Partial<MonitorInput>) {
    setDirty(true);
    setDraft((previous) => ({ ...previous, ...fields }));
    setError("");
    setResult(undefined);
  }
  function changeOp(op: MonitorInput["op"]) {
    change({
      op,
      right:
        op === "value"
          ? undefined
          : draft.right ?? defaultTerm(source, draft.left),
      unit:
        op === "percent" || op === "change"
          ? "%"
          : percent
          ? metricUnit(source, draft.left.field)
          : draft.unit,
    });
  }
  async function submit(action: "preview" | "save") {
    if (busy || !valid) return;
    setBusy(action);
    setError("");
    setResult(undefined);
    const input = {
      ...draft,
      name: draft.name.trim() || fallback,
      unit: draft.unit.trim(),
      definition: draft.definition?.trim(),
    };
    try {
      if (action === "save") await onSave(input);
      else {
        const test = await boardMonitorsApi.preview(input);
        if (test.value == null || test.error)
          setError(test.error || t("boards.page.noData"));
        else setResult(test.value);
      }
    } catch (err) {
      setError(parseApiError(err)?.message || t(key + "failed"));
    } finally {
      setBusy(undefined);
    }
  }
  return (
    <Modal
      open
      centered
      width={920}
      title={
        <div className={styles.row}>
          {t(key + (existing ? "edit" : "new"))}
          {onChat && !dirty && (
            <Button
              type="link"
              size="small"
              disabled={!!busy}
              icon={<PromptIcon size={14} />}
              onClick={() => onChat(draft.cardId)}
            >
              {t("boards.monitorChat.entry")}
            </Button>
          )}
        </div>
      }
      maskClosable={false}
      onCancel={busy ? undefined : onCancel}
      closable={!busy}
      footer={
        <div className={styles.stack}>
          {error && <Alert showIcon type="warning" message={error} />}
          <div className={styles.toolbar}>
            <div className={styles.row}>
              <Button
                icon={<Calculator size={15} />}
                onClick={() => void submit("preview")}
                loading={busy === "preview"}
                disabled={!valid || busy === "save"}
              >
                {t(key + "preview")}
              </Button>
              {result != null && (
                <output>
                  {t(key + "previewValue")}{" "}
                  <strong>
                    {result}
                    {draft.unit}
                  </strong>
                </output>
              )}
            </div>
            <div className={styles.row}>
              <Button disabled={!!busy} onClick={onCancel}>
                {t("common.cancel")}
              </Button>
              <Button
                type="primary"
                disabled={!valid || !!busy}
                loading={busy === "save"}
                onClick={() => void submit("save")}
              >
                {t("common.save")}
              </Button>
            </div>
          </div>
        </div>
      }
    >
      <div className={styles.body}>
        <Form
          layout="vertical"
          component="div"
          disabled={!!busy}
          className={styles.editor}
        >
          <div className={styles.grid}>
            <Form.Item
              label={t(key + "card")}
              htmlFor="monitor-card"
              className={styles.full}
            >
              {existing ? (
                <Input
                  id="monitor-card"
                  value={draft.boardName + " · " + draft.cardTitle}
                  readOnly
                />
              ) : (
                <Select
                  id="monitor-card"
                  value={draft.cardId}
                  showSearch
                  optionFilterProp="label"
                  options={sources.map(({ id, label }) => ({
                    value: id,
                    label,
                  }))}
                  onChange={(id) => {
                    const next = initialMonitor(
                      board,
                      sources.find((s) => s.id === id)!,
                    );
                    change({
                      ...next,
                      right: undefined,
                      filter: undefined,
                      target: undefined,
                      threshold: undefined,
                      definition: undefined,
                    });
                  }}
                />
              )}
            </Form.Item>
            <div className={styles.full + " " + styles.muted}>
              {source.table && (
                <div>
                  {[source.table.source, source.table.scope]
                    .filter(Boolean)
                    .join(" · ")}
                </div>
              )}
              {t(key + "scope")}
            </div>
            <Form.Item
              label={t(key + "formula")}
              htmlFor="monitor-op"
              className={styles.full}
            >
              <Select<MonitorInput["op"]>
                id="monitor-op"
                value={draft.op}
                onChange={changeOp}
                options={operators.map((value) => ({
                  value,
                  label: t(key + value),
                }))}
              />
            </Form.Item>
            <TermFields
              id="left"
              source={source}
              term={draft.left}
              onChange={(left) =>
                change({
                  left,
                  unit:
                    percent || draft.recipe
                      ? draft.unit
                      : metricUnit(source, left.field),
                })
              }
            />
            {draft.right && (
              <TermFields
                id="right"
                source={source}
                term={draft.right}
                onChange={(right) => change({ right })}
              />
            )}
            {draft.recipe && (
              <>
                <Form.Item
                  label={t(key + "dimension")}
                  htmlFor="monitor-dimension"
                >
                  {source.table ? (
                    <Select
                      id="monitor-dimension"
                      showSearch
                      allowClear
                      value={field}
                      options={source.table.columns.map((value) => ({ value }))}
                      placeholder={t(key + "allRows")}
                      onChange={(value) =>
                        change({
                          filter: value
                            ? { field: value, value: "" }
                            : undefined,
                        })
                      }
                    />
                  ) : (
                    <Input
                      id="monitor-dimension"
                      value={field ?? ""}
                      placeholder={t(key + "allRows")}
                      onChange={(e) =>
                        change({
                          filter: e.target.value
                            ? { field: e.target.value, value: "" }
                            : undefined,
                        })
                      }
                    />
                  )}
                </Form.Item>
                <Form.Item label={t(key + "equals")} htmlFor="monitor-equals">
                  <AutoComplete
                    id="monitor-equals"
                    value={draft.filter?.value ?? ""}
                    disabled={!field || !!busy}
                    options={values}
                    filterOption={(text, option) =>
                      String(option?.value)
                        .toLowerCase()
                        .includes(text.toLowerCase())
                    }
                    onChange={(value) =>
                      change({ filter: field ? { field, value } : undefined })
                    }
                  />
                </Form.Item>
              </>
            )}
            <div className={styles.full + " " + styles.muted}>
              {calculation}
            </div>
          </div>
          <div className={styles.grid}>
            <Form.Item
              label={t(key + "name")}
              htmlFor="monitor-name"
              className={styles.full}
            >
              <Input
                id="monitor-name"
                value={draft.name}
                maxLength={120}
                placeholder={fallback}
                onChange={(e) => change({ name: e.target.value })}
              />
            </Form.Item>
            <Form.Item
              label={t(key + "definition")}
              htmlFor="monitor-definition"
              className={styles.full}
            >
              <Input
                id="monitor-definition"
                maxLength={2000}
                value={draft.definition ?? ""}
                placeholder={t(key + "definitionHint")}
                onChange={(e) => change({ definition: e.target.value })}
              />
            </Form.Item>
            <Form.Item label={t("boards.page.unit")} htmlFor="monitor-unit">
              <Input
                id="monitor-unit"
                maxLength={40}
                value={draft.unit}
                disabled={percent || !!busy}
                placeholder={t(key + "optional")}
                onChange={(e) => change({ unit: e.target.value })}
              />
            </Form.Item>
            <Form.Item label={t(key + "target")} htmlFor="monitor-target">
              <InputNumber
                id="monitor-target"
                value={draft.target ?? null}
                placeholder={t(key + "optional")}
                onChange={(value) => change({ target: value ?? undefined })}
              />
            </Form.Item>
            <div className={styles.panel + " " + styles.full}>
              <div className={styles.toolbar}>
                <Checkbox
                  checked={draft.enabled}
                  onChange={(e) => change({ enabled: e.target.checked })}
                >
                  {t(key + "enabled")}
                </Checkbox>
                <div className={styles.row}>
                  <label htmlFor="monitor-interval">
                    {t(key + "interval")}
                  </label>
                  <InputNumber
                    id="monitor-interval"
                    min={1}
                    precision={0}
                    value={draft.intervalMinutes || null}
                    suffix={t(key + "minutes")}
                    onChange={(value) =>
                      change({ intervalMinutes: value ?? 0 })
                    }
                  />
                </div>
              </div>
              <div className={styles.row}>
                <BellRing size={15} />
                <label htmlFor="monitor-notify">{t(key + "notify")}</label>
                <Switch
                  id="monitor-notify"
                  size="small"
                  checked={notify}
                  onChange={(enabled) =>
                    change({
                      comparison: enabled ? "gt" : "none",
                      threshold: undefined,
                      consecutive: 1,
                    })
                  }
                />
              </div>
              {notify && (
                <>
                  <div className={styles.grid}>
                    <Form.Item
                      label={t(key + "operator")}
                      htmlFor="monitor-comparison"
                    >
                      <Select<MonitorInput["comparison"]>
                        id="monitor-comparison"
                        value={draft.comparison}
                        options={comparisons.map((value) => ({
                          value,
                          label: t(key + value),
                        }))}
                        onChange={(comparison) => change({ comparison })}
                      />
                    </Form.Item>
                    <Form.Item
                      label={t(key + "threshold")}
                      htmlFor="monitor-threshold"
                    >
                      <InputNumber
                        id="monitor-threshold"
                        value={draft.threshold ?? null}
                        suffix={draft.unit}
                        onChange={(value) =>
                          change({ threshold: value ?? undefined })
                        }
                      />
                    </Form.Item>
                    <Form.Item
                      label={t(key + "consecutive")}
                      htmlFor="monitor-consecutive"
                    >
                      <InputNumber
                        id="monitor-consecutive"
                        min={1}
                        precision={0}
                        value={draft.consecutive || null}
                        onChange={(value) =>
                          change({ consecutive: value ?? 0 })
                        }
                      />
                    </Form.Item>
                    <Checkbox
                      checked={draft.notifyRecovery}
                      onChange={(e) =>
                        change({ notifyRecovery: e.target.checked })
                      }
                    >
                      {t(key + "recovery")}
                    </Checkbox>
                    <Form.Item
                      label={t(key + "deliveryMode")}
                      htmlFor="monitor-delivery"
                    >
                      <Select<NonNullable<MonitorInput["deliveryMode"]>>
                        id="monitor-delivery"
                        value={draft.deliveryMode ?? "immediate"}
                        options={[
                          {
                            value: "immediate",
                            label: t(key + "immediate"),
                          },
                          { value: "summary", label: t(key + "summaryMode") },
                        ]}
                        onChange={(deliveryMode) => change({ deliveryMode })}
                      />
                    </Form.Item>
                    <Form.Item
                      label={t(key + "severity")}
                      htmlFor="monitor-severity"
                    >
                      <Select<NonNullable<MonitorInput["severity"]>>
                        id="monitor-severity"
                        value={draft.severity ?? "normal"}
                        options={[
                          { value: "normal", label: t(key + "normalSeverity") },
                          { value: "urgent", label: t(key + "urgent") },
                        ]}
                        onChange={(severity) => change({ severity })}
                      />
                    </Form.Item>
                  </div>
                  <div className={styles.muted}>{t(key + "delivery")}</div>
                </>
              )}
            </div>
          </div>
        </Form>
      </div>
    </Modal>
  );
}
