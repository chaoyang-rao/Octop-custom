import { Alert, Button, Input } from "antd";
import type { OnMount } from "@monaco-editor/react";
import { CircleCheck, CodeXml, Play, Undo2, Wrench } from "lucide-react";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import { generateWidgetCode, refreshBoardCard } from "../../api/modules/boards";
import { useTheme } from "../../context/ThemeContext";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { parseApiError } from "../../utils/apiError";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import CodeWidget from "./CodeWidget";
import { planBoard } from "./model";
import { tableFromQuery } from "./smartData";
import type { BoardTable } from "./types";
import styles from "./CodeEditorPanel.module.less";

const MonacoEditor = lazy(() => import("../../components/monaco"));
const key = "boards.code.";
const example = [
  "function render({ columns, rows, title, dark, state, event }) {",
  '  if (event?.action === "toggle") {',
  "    state.open = state.open === event.value ? null : event.value;",
  "  }",
  '  const color = dark ? "#a5b4fc" : "#4338ca";',
  "  return `<strong>${escapeHtml(title)}</strong>` +",
  "    rows.map((row, i) => {",
  "      const open = state.open === String(i);",
  '      return `<div style="padding:8px;color:${color}">',
  '        <button data-action="toggle" data-value="${i}">',
  '          ${open ? "−" : "+"} ${escapeHtml(row[0])}',
  "        </button>` + (open ? row.map((value, j) =>",
  '          `<div data-row="${i}" data-col="${j}">',
  "            ${escapeHtml(columns[j])} · ${escapeHtml(value)}",
  "          </div>`",
  '        ).join("") : "") + "</div>";',
  '    }).join("");',
  "}",
].join("\n");

export type CodeSource = { recipe: string; table?: BoardTable };

type Props = {
  code: string;
  prompt: string;
  table?: BoardTable;
  recipe?: string;
  query: boolean;
  onSource: (source: CodeSource) => void;
  onCode: (source: string) => void;
  onTitle: (title: string) => void;
  onPrompt: (prompt: string) => void;
  onBusy: (busy: boolean) => void;
  onReady: (ready: boolean) => void;
};

type Run = {
  id: number;
  source: string;
  code: string;
  ready?: boolean;
  error?: string;
  diagnostic?: string;
};
type Draft = { code: string; title: string };

function revision(table?: BoardTable) {
  return table?.rows.length
    ? JSON.stringify([
        table.id,
        table.columns,
        table.fetchedAt,
        table.scope,
        table.rows.length,
      ])
    : "";
}

export default function CodeEditorPanel({
  code,
  prompt,
  table,
  recipe,
  query,
  onSource,
  onCode,
  onTitle,
  onPrompt,
  onBusy,
  onReady,
}: Props) {
  const { t } = useTranslation();
  const { isDark } = useTheme();
  const timeZone = useServerTimezone();
  const editor = useRef<Parameters<OnMount>[0]>();
  const running = useRef<AbortController>();
  const nextId = useRef(1);
  const source = revision(table);
  const [run, setRun] = useState<Run | undefined>(() =>
    code && source ? { id: 0, source, code } : undefined,
  );
  useEffect(() => {
    setRun((prev) => (prev?.source === source ? prev : undefined));
  }, [source]);
  const [previous, setPrevious] = useState<Draft>();
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const live =
    run?.code === code && source === run.source && !!source ? run : undefined;
  const oversized = code.length > 65536;
  const canQuery = query && (!!recipe || !!prompt.trim());
  const canRun = !!code.trim() && !oversized && (!!source || canQuery);
  const line = Number(live?.diagnostic?.split(":").pop()) || 0;

  useLayoutEffect(() => {
    onReady(!busy && !error && !oversized && live?.ready === true);
  }, [busy, error, oversized, live?.ready, onReady]);

  const stop = useCallback(() => {
    running.current?.abort();
    running.current = undefined;
    setBusy(false);
    onBusy(false);
  }, [onBusy]);
  useEffect(() => {
    function hide() {
      if (document.hidden) {
        stop();
        setRun(undefined);
      }
    }
    document.addEventListener("visibilitychange", hide);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      running.current?.abort();
    };
  }, [stop]);

  function updateCode(text: string) {
    if (text === code) return;
    onCode(text);
    setRun(undefined);
    setError("");
  }

  function replace(next: Draft) {
    if (next.code !== code && code) setPrevious({ code, title });
    updateCode(next.code);
    setTitle(next.title);
    onTitle(next.title);
  }

  function begin(text: string, data: BoardTable) {
    setError("");
    setRun({ id: nextId.current++, code: text, source: revision(data) });
  }

  async function execute(action: "write" | "fix" | "run" | "query") {
    if (running.current) return;
    const controller = new AbortController();
    running.current = controller;
    const { signal } = controller;
    setBusy(true);
    onBusy(true);
    onReady(false);
    setError("");
    setRun(undefined);
    const request = prompt.trim();
    try {
      let data = table;
      if (query && (action === "query" || !source)) {
        let read;
        let warnings: string[] = [];
        if (recipe && action !== "query") {
          read = await refreshBoardCard(recipe, signal);
        } else {
          if (request.length > 1200) {
            setError(t(key + "queryLong"));
            return;
          }
          const plan = await planBoard(request, signal);
          if (signal.aborted) return;
          if (plan.previews.length !== 1) {
            setError(
              plan.previews.length
                ? t("boards.smart.widgetMultiple")
                : plan.warnings.join(" ") ||
                    t("boards.smart.widgetUnavailable"),
            );
            return;
          }
          read = plan.previews[0];
          warnings = plan.warnings;
        }
        if (signal.aborted) return;
        data = tableFromQuery("preview", read.title, read);
        data.warnings = [...new Set([...data.warnings, ...warnings])];
        onSource({ recipe: read.recipe, table: data });
        setRun(undefined);
      }
      if (!data?.rows.length) {
        setError(t("boards.smart.unavailable"));
        return;
      }
      if (action === "query") return;
      if (action === "run") {
        begin(code, data);
        return;
      }
      const draft = await generateWidgetCode(
        request || t(key + "repairPrompt"),
        data,
        signal,
        code || undefined,
        action === "fix" ? live?.diagnostic || "runtime" : undefined,
      );
      if (signal.aborted) return;
      replace(draft);
      begin(draft.code, data);
    } catch (e) {
      if (!signal.aborted)
        setError(parseApiError(e)?.message || t("boards.smart.generateFailed"));
    } finally {
      if (running.current === controller) stop();
    }
  }

  return (
    <div className={styles.panel}>
      <div className={styles.request}>
        <Input.TextArea
          aria-label={t(key + "prompt")}
          placeholder={t(key + (query && !recipe ? "newQuery" : "example"))}
          autoSize={{ minRows: 2, maxRows: 4 }}
          maxLength={2400}
          value={prompt}
          onChange={(event) => onPrompt(event.target.value)}
        />
        <div className={styles.tools}>
          {busy ? (
            <Button disabled={false} onClick={stop}>
              {t(key + "stop")}
            </Button>
          ) : (
            <Button
              type="primary"
              icon={<CodeXml size={15} />}
              disabled={!prompt.trim() || oversized || (!source && !canQuery)}
              onClick={() => void execute("write")}
            >
              {t(key + (code ? "rewrite" : "write"))}
            </Button>
          )}
          {query && (
            <Button
              size="small"
              disabled={busy || !prompt.trim()}
              onClick={() => void execute("query")}
            >
              {t(key + (recipe ? "requery" : "fetch"))}
            </Button>
          )}
        </div>
      </div>
      <span className={styles.hint}>
        {t(key + (query && recipe ? "keepQuery" : "privacy"))}
      </span>
      {source && table ? (
        <div className={styles.fields}>
          <strong>{table.source}</strong>
          <span>{table.scope}</span>
          <time dateTime={table.fetchedAt}>
            {formatServerIsoDateTime(table.fetchedAt, timeZone)}
          </time>
          {table.columns.map((col, i) => (
            <code key={i}>{col}</code>
          ))}
        </div>
      ) : (
        <span className={styles.hint}>
          {t(query ? key + "getFirst" : "boards.smart.unavailable")}
        </span>
      )}
      {table?.warnings.map((warning, i) => (
        <span key={i} className={styles.warning}>
          {warning}
        </span>
      ))}
      {(error || oversized) && (
        <Alert
          type="warning"
          showIcon
          message={oversized ? t(key + "tooLong") : error}
        />
      )}
      <div className={styles.split}>
        <div className={styles.pane}>
          <div className={styles.bar}>
            <strong>JavaScript</strong>
            <div className={styles.tools}>
              {!code && (
                <Button
                  type="text"
                  size="small"
                  onClick={() => replace({ code: example, title: "" })}
                >
                  {t(key + "loadExample")}
                </Button>
              )}
              {previous && (
                <Button
                  type="text"
                  size="small"
                  icon={<Undo2 size={14} />}
                  onClick={() => replace(previous)}
                >
                  {t(key + "previous")}
                </Button>
              )}
              <Button
                icon={<Play size={13} />}
                disabled={!canRun || busy}
                size="small"
                onClick={() => void execute("run")}
              >
                {t(key + "run")}
              </Button>
            </div>
          </div>
          <div className={styles.editor}>
            <Suspense fallback={t("common.loading")}>
              <MonacoEditor
                language="javascript"
                theme={isDark ? "vs-dark" : "light"}
                height="100%"
                value={code}
                loading={t("common.loading")}
                onChange={(v) => updateCode(v ?? "")}
                onMount={(instance) => {
                  editor.current = instance;
                }}
                options={{
                  ariaLabel: t(key + "sourceCode"),
                  readOnly: busy,
                  automaticLayout: true,
                  fontSize: 13,
                  tabSize: 2,
                  wordWrap: "on",
                  minimap: { enabled: false },
                  scrollBeyondLastLine: false,
                  lineNumbersMinChars: 3,
                  folding: false,
                  fixedOverflowWidgets: true,
                }}
              />
            </Suspense>
          </div>
        </div>
        <div className={styles.pane}>
          <div className={styles.bar}>
            <strong>{t(key + "result")}</strong>
            {live?.ready && !busy && !error && (
              <span className={styles.ok}>
                <CircleCheck size={14} />
                {t(key + "ready")}
              </span>
            )}
          </div>
          <div className={styles.preview}>
            {busy && <span role="status">{t(key + "pending")}</span>}
            {!busy && !live && (
              <div className={styles.empty}>
                {t(key + (code ? "dirty" : "empty"))}
              </div>
            )}
            {!busy && live && table && !oversized && (
              <CodeWidget
                key={live.id}
                code={live.code}
                table={table}
                onReady={(failure, diagnostic) => {
                  setRun((prev) =>
                    prev?.id === live.id &&
                    (prev.ready !== (failure === null) ||
                      prev.error !== (failure ?? undefined) ||
                      prev.diagnostic !== diagnostic)
                      ? {
                          ...prev,
                          ready: failure === null,
                          error: failure ?? undefined,
                          diagnostic,
                        }
                      : prev,
                  );
                }}
              />
            )}
            {!busy && live?.error && (
              <div className={styles.tools}>
                {line > 0 && (
                  <Button
                    size="small"
                    onClick={() => {
                      editor.current?.revealLineInCenter(line);
                      editor.current?.setPosition({
                        lineNumber: line,
                        column: 1,
                      });
                      editor.current?.focus();
                    }}
                  >
                    {t(key + "line", { line })}
                  </Button>
                )}
                <Button
                  size="small"
                  icon={<Wrench size={14} />}
                  onClick={() => void execute("fix")}
                >
                  {t(key + "fix")}
                </Button>
              </div>
            )}
          </div>
        </div>
      </div>
      <details>
        <summary>{t(key + "reference")}</summary>
        <code>
          function render(&#123; columns, rows, title, scope, width, dark,
          state, event &#125;)
        </code>
        <p>{t(key + "signature")}</p>
        <p>{t(key + "events")}</p>
      </details>
    </div>
  );
}
