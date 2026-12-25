import { App, Button, Skeleton } from "antd";
import {
  Clipboard,
  Download,
  FileText,
  LocateFixed,
  Play,
  RefreshCw,
} from "lucide-react";
import { AnalysisIcon } from "./boardIcons";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import ReportToSelf from "./ReportToSelf";
import { askBoard } from "../../api/modules/boards";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { parseApiError } from "../../utils/apiError";
import { copyText } from "../../utils/copyText";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import { isInAppBrowser } from "../../utils/inAppBrowser";
import { saveBlobAsFile } from "../../utils/saveBlobAsFile";
import { LinkedAction } from "./BoardActions";
import CodeWidget from "./CodeWidget";
import GeneratedWidget from "./GeneratedWidget";
import type {
  Board,
  BoardCard,
  BoardCell,
  BoardPoint,
  BoardTable,
} from "./types";
import styles from "./Smart.module.less";

const key = "boards.smart.";
type Props = {
  card: BoardCard;
  board: Board;
  datasets: Record<string, BoardTable>;
  onRefresh: () => void;
  onJump: (id: string) => void;
  loading: boolean;
  onPoint?: (point: BoardPoint) => void;
};

function csvCell(value: BoardCell) {
  if (typeof value === "number") return String(value);
  // Treat text cells as literals even when Excel would read them as formulas.
  const field = value ?? "";
  const safe = /^[\s\uFEFF]*[=+@-]/.test(field) ? "'" + field : field;
  return '"' + safe.replace(/"/g, '""') + '"';
}

export function csvData(
  tables: BoardTable[],
  headers: string[],
  timezone: string,
) {
  const row = (fields: BoardCell[]) => fields.map(csvCell).join(",");
  const names = tables.map((t) =>
    t.columns.map((label, i, all) =>
      all.indexOf(label) === i ? label : label + " #" + (i + 1),
    ),
  );
  const columns = [...new Set(names.flat())];
  const lines = [row([...headers, ...columns])];
  tables.forEach((t, i) => {
    const details = [
      t.title,
      t.source,
      t.scope,
      formatServerIsoDateTime(t.fetchedAt, timezone),
      t.warnings.join(" / "),
    ];
    const positions = columns.map((c) => names[i].indexOf(c));
    const prefix = row(details) + ",";
    for (const cells of t.rows)
      lines.push(prefix + row(positions.map((index) => cells[index] ?? null)));
  });
  return new Blob(["\ufeff", lines.join("\r\n")], {
    type: "text/csv;charset=utf-8",
  });
}

export function CopyResult({ text }: { text: string }) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  return (
    <Button
      type="text"
      size="small"
      icon={<Clipboard size={14} />}
      onClick={async () => {
        if (await copyText(text)) message.success(t(key + "copied"));
        else message.error(t(key + "copyFailed"));
      }}
    >
      {t(key + "copy")}
    </Button>
  );
}

function Analysis({
  tables,
  prompt,
  auto,
  button,
}: {
  tables: BoardTable[];
  prompt: string;
  auto: boolean;
  button?: string;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState("");
  const running = useRef<AbortController>();
  async function run() {
    if (running.current || document.hidden || !prompt.trim()) return;
    const controller = new AbortController();
    running.current = controller;
    setBusy(true);
    setError("");
    setAnswer("");
    setWarnings([]);
    try {
      const result = await askBoard(prompt, tables, controller.signal);
      if (controller.signal.aborted) return;
      setAnswer(result.answer);
      setWarnings(result.warnings);
    } catch (e) {
      if (!controller.signal.aborted)
        setError(parseApiError(e)?.message ?? t(key + "failed"));
    } finally {
      if (running.current === controller) {
        running.current = undefined;
        setBusy(false);
      }
    }
  }
  function cancel() {
    running.current?.abort();
    running.current = undefined;
    setBusy(false);
  }
  // Parent keys this subtree by the complete input revision so stale answers can't leak through.
  const initial = useRef(run);
  useEffect(() => {
    const timer = auto
      ? window.setTimeout(() => void initial.current(), 450)
      : undefined;
    return () => {
      window.clearTimeout(timer);
      running.current?.abort();
    };
  }, [auto]);
  return (
    <>
      {!button && (
        <div className={styles.summary}>
          <span>
            <AnalysisIcon size={14} />
            {t(key + (auto ? "autoStatus" : "manual"))}
          </span>
          {answer && <CopyResult text={answer} />}
        </div>
      )}
      {busy ? (
        <div role="status" className={styles.summary}>
          <span>{t(key + "running")}</span>
          <Button size="small" type="text" onClick={cancel}>
            {t(key + "cancel")}
          </Button>
        </div>
      ) : (
        <Button
          className={styles.action}
          icon={button ? <FileText size={15} /> : <Play size={14} />}
          type={button ? "primary" : "default"}
          onClick={() => void run()}
        >
          {button || t(key + (answer ? "again" : error ? "retry" : "run"))}
        </Button>
      )}
      {!answer && !busy && !error && (
        <div className={styles.instruction}>{prompt}</div>
      )}
      {error && (
        <div role="alert" className={styles.warning}>
          {error}
        </div>
      )}
      {answer && <div className={styles.result}>{answer}</div>}
      {button && answer && <CopyResult text={answer} />}
      {answer && <ReportToSelf text={[answer, ...warnings].join("\n")} />}
      {warnings.map((text, i) => (
        <div className={styles.warning} key={i}>
          {text}
        </div>
      ))}
    </>
  );
}

export default function SmartCard({
  card,
  board,
  datasets,
  onRefresh,
  onJump,
  loading,
  onPoint,
}: Props) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const timeZone = useServerTimezone();
  const smart = card.smart;
  if (!smart)
    return <span className={styles.warning}>{t(key + "unavailable")}</span>;
  const { action, targetId, sourceIds } = smart;
  if (
    card.type === "action" &&
    (action === "expert" || action === "automation")
  )
    return (
      <LinkedAction
        key={JSON.stringify(smart)}
        smart={smart}
        title={card.title || t(key + action)}
      />
    );
  if (card.type === "action" && action === "refresh")
    return (
      <Button
        className={styles.action}
        type="primary"
        icon={<RefreshCw size={15} />}
        loading={loading}
        onClick={onRefresh}
      >
        {card.title || t(key + "refresh")}
      </Button>
    );
  if (card.type === "action" && action === "jump") {
    const target = board.cards.find((c) => c.id === targetId);
    return target ? (
      <Button
        type="primary"
        className={styles.action}
        icon={<LocateFixed size={15} />}
        onClick={() => onJump(target.id)}
      >
        {card.title || t(key + "jump")}
      </Button>
    ) : (
      <span className={styles.warning}>{t(key + "missing")}</span>
    );
  }
  const items = card.type === "widget" && card.recipe ? [card.id] : sourceIds;
  const tables = items.map((id) => datasets[id]);
  if (
    !items.length ||
    items.some((id) => !board.cards.some((item) => item.id === id))
  )
    return <span className={styles.warning}>{t(key + "missing")}</span>;
  if (tables.some((table) => !table?.rows.length)) {
    return loading ? (
      <Skeleton active title={false} paragraph={{ rows: 2 }} />
    ) : (
      <span className={styles.warning}>{t(key + "unavailable")}</span>
    );
  }
  if (card.type === "widget" && !smart.spec && !smart.code)
    return <span className={styles.warning}>{t(key + "unavailable")}</span>;
  const title = card.title || t(key + "report");
  async function download() {
    if (isInAppBrowser()) {
      message.warning(t(key + "openBrowser"));
      return;
    }
    try {
      const blob = csvData(tables, t(key + "csvColumns").split(","), timeZone);
      await saveBlobAsFile(
        blob,
        (card.title || board.name).replace(/[\\/:*?"<>|]/g, "-") + ".csv",
      );
    } catch {
      message.error(t(key + "csvFailed"));
    }
  }
  return (
    <div className={styles.smart}>
      {card.type === "widget" && smart.code ? (
        <CodeWidget code={smart.code} table={tables[0]} onPoint={onPoint} />
      ) : card.type === "widget" && smart.spec ? (
        <GeneratedWidget
          table={tables[0]}
          spec={smart.spec}
          onPoint={onPoint}
        />
      ) : action === "csv" ? (
        <Button
          className={styles.action}
          type="primary"
          icon={<Download size={15} />}
          onClick={() => void download()}
        >
          {card.title || t(key + "csv")}
        </Button>
      ) : (
        <Analysis
          key={JSON.stringify([
            smart,
            tables.map((d) => [
              d.id,
              d.title,
              d.scope,
              d.fetchedAt,
              d.columns,
              d.rows,
              d.warnings,
            ]),
          ])}
          tables={tables}
          prompt={smart.prompt}
          auto={card.type === "analysis" && !!smart.auto}
          button={card.type === "action" ? title : undefined}
        />
      )}
      <div className={styles.sources}>
        {tables.map((table) => (
          <div key={table.id}>
            {table.title !== card.title && <strong>{table.title} · </strong>}
            {table.source} · {t(key + "rows", { count: table.rows.length })}
            {table.scope && <div>{table.scope}</div>}
            <time dateTime={table.fetchedAt}>
              {t("boards.page.updated")}{" "}
              {formatServerIsoDateTime(table.fetchedAt, timeZone)}
            </time>
            {table.warnings.map((text, i) => (
              <div className={styles.warning} key={i}>
                {text}
              </div>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
