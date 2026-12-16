import {
  Alert,
  App,
  Button,
  Checkbox,
  Drawer,
  Input,
  Segmented,
  Select,
} from "antd";
import type { OnMount } from "@monaco-editor/react";
import {
  Braces,
  Check,
  ClipboardCopy,
  PanelsTopLeft,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Terminal,
  Undo2,
  Wrench,
  X,
} from "lucide-react";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import { generatePageCode, refreshBoardCard } from "../../api/modules/boards";
import { useTheme } from "../../context/ThemeContext";
import { parseApiError } from "../../utils/apiError";
import { cardTitle } from "./BoardData";
import BoardPageRuntime from "./BoardPageRuntime";
import { planBoard } from "./model";
import { pageTables, type PageDraft } from "./pageModel";
import { tableFromQuery } from "./smartData";
import {
  refreshOptions,
  type Board,
  type BoardCard,
  type BoardTable,
} from "./types";
import styles from "./BoardPageStudio.module.less";

const Monaco = lazy(() => import("../../components/monaco"));
const ns = "boards.studio.";
const page = "boards.page.";
const codeKey = "boards.code.";
type Tables = Record<string, BoardTable>;
interface Props {
  board: Board;
  datasets: Tables;
  loading: boolean;
  initialPrompt?: string;
  editing: boolean;
  onClose: () => void;
  onSave: (draft: PageDraft, asCopy: boolean) => boolean;
}
type Mode = "current" | "mcp" | "blank";
type Draft = Omit<PageDraft, "cards"> & {
  mode: Mode;
  ids: string[];
  fetched: BoardCard[];
  warnings: string[];
};
type Attempt = {
  id: number;
  error?: string;
  diagnostic?: string;
  verified?: string;
};

export default function BoardPageStudio({
  board,
  datasets,
  loading,
  initialPrompt,
  editing,
  onClose,
  onSave,
}: Props) {
  const { t } = useTranslation();
  const { modal } = App.useApp();
  const { isDark } = useTheme();
  const current = board.cards.filter((c) => c.recipe || c.metrics.length);
  const [initial] = useState<Draft>(() => ({
    name: editing ? board.name : "",
    code: editing ? board.page?.code ?? "" : "",
    prompt: initialPrompt ?? (editing ? board.page?.prompt ?? "" : ""),
    refreshMinutes: board.refreshMinutes,
    mode: editing
      ? current.length
        ? "current"
        : "blank"
      : !current.length ||
        /MCP|查询|取数|获取|fetch|query/i.test(initialPrompt ?? "")
      ? "mcp"
      : "current",
    ids: current.map((c) => c.id),
    fetched: [],
    warnings: [],
  }));
  const [draft, setDraft] = useState(initial);
  const [previous, setPrevious] = useState<Draft>();
  const [results, setResults] = useState<Tables>({});
  const [tab, setTab] = useState<"preview" | "source">("preview");
  const [collapsed, setCollapsed] = useState(false);
  const [attempt, setAttempt] = useState<Attempt | undefined>(
    initial.code ? { id: 0 } : undefined,
  );
  const [error, setError] = useState("");
  const [pending, setPending] = useState<"read" | "write">();
  const editor = useRef<Parameters<OnMount>[0]>();
  const controller = useRef<AbortController>();
  const jumpOnMount = useRef<number>();
  const sequence = useRef(0);
  const { name, code, prompt, mode, ids, fetched, refreshMinutes } = draft;
  const title = name.trim() || t(ns + "defaultName");
  const choices = mode === "current" ? current : mode === "mcp" ? fetched : [];
  const cards = choices.filter((c) => ids.includes(c.id));
  const data = mode === "current" ? datasets : results;
  const tables = pageTables(cards, data);
  const busy = !!pending;
  const blank = mode === "blank";
  const firstRead = mode === "mcp" && !fetched.length;
  const missing =
    !blank &&
    (!cards.length ||
      ids.length !== cards.length ||
      cards.some((c) => !data[c.id]?.rows.length));
  const tooLong = code.length > 65536;
  const runnable = !missing && !!code.trim() && !tooLong;
  // A previous frame must never approve a changed binding or refreshed data.
  const revision = JSON.stringify([
    title,
    isDark,
    Object.values(tables).map((d) => [
      d.id,
      d.columns,
      d.scope,
      d.fetchedAt,
      d.rows.length,
    ]),
  ]);
  const verified =
    !!attempt && attempt.verified === revision && runnable && !busy && !error;
  const line = Number(attempt?.diagnostic?.split(":").pop()) || 0;
  function run() {
    setAttempt({ id: ++sequence.current });
    setError("");
    setTab("preview");
  }
  function changeBinding(changes: Partial<Draft>) {
    if (attempt && code) setPrevious(draft);
    setDraft({ ...draft, ...changes });
    setAttempt(undefined);
    setError("");
  }
  const stop = useCallback(() => {
    controller.current?.abort();
    controller.current = undefined;
    setPending(undefined);
  }, []);
  useEffect(() => {
    function hide() {
      if (document.hidden) {
        setResults({});
      }
    }
    document.addEventListener("visibilitychange", hide);
    return () => {
      controller.current?.abort();
      document.removeEventListener("visibilitychange", hide);
    };
  }, []);

  async function generate(action: "fetch" | "restore" | "write" | "fix") {
    if (controller.current) return;
    const task = new AbortController();
    controller.current = task;
    const { signal } = task;
    setError("");
    const request = prompt.trim();
    let next = draft;
    let sources = tables;
    try {
      if (action === "restore") {
        setPending("read");
        const restored: Tables = {};
        for (const card of cards) {
          if (!card.recipe) continue;
          try {
            const item = await refreshBoardCard(card.recipe, signal);
            if (signal.aborted) return;
            restored[card.id] = tableFromQuery(card.id, item.title, item);
          } catch {
            if (signal.aborted) return;
            // Keep the unavailable item visible so its binding can be deselected explicitly.
          }
        }
        if (!document.hidden) setResults(restored);
        if (code) run();
        return;
      }
      if (action === "fetch" || firstRead) {
        if (request.length > 1200) {
          setError(t(ns + "tooLong"));
          return;
        }
        setPending("read");
        const plan = await planBoard(request, signal);
        if (signal.aborted) return;
        if (!plan.cards.length) {
          setError(plan.warnings.join(" ") || t(ns + "unsupported"));
          return;
        }
        const fresh = Object.fromEntries(
          plan.cards.map((c, i) => {
            const item = plan.previews[i];
            return [c.id, tableFromQuery(c.id, item.title, item)];
          }),
        );
        next = {
          ...draft,
          mode: "mcp",
          fetched: plan.cards,
          ids: plan.cards.map((c) => c.id),
          warnings: plan.warnings,
          refreshMinutes: editing ? refreshMinutes : plan.refreshMinutes,
        };
        if (!document.hidden) {
          const prior = Object.fromEntries(
            fetched
              .filter((card) => results[card.id])
              .map((card) => [card.id, results[card.id]]),
          );
          setResults({ ...prior, ...fresh });
        }
        setDraft(next);
        setAttempt(undefined);
        if (action === "fetch") {
          if (code) setPrevious(draft);
          return;
        }
        sources = pageTables(next.fetched, fresh);
        if (next.fetched.some((c) => !fresh[c.id]?.rows.length)) {
          setError(t(ns + "unavailable"));
          return;
        }
      }
      setPending("write");
      const result = await generatePageCode(
        request || t(codeKey + "repairPrompt"),
        sources,
        signal,
        code || undefined,
        action === "fix" ? attempt?.diagnostic ?? "runtime" : undefined,
      );
      if (signal.aborted) return;
      if (code && result.code !== code) setPrevious(draft);
      setDraft({
        ...next,
        code: result.code,
        name: name.trim() ? name : result.title.slice(0, 60),
      });
      run();
    } catch (e) {
      if (!signal.aborted)
        setError(parseApiError(e)?.message || t(ns + "error"));
    } finally {
      if (controller.current === task) {
        controller.current = undefined;
        setPending(undefined);
      }
    }
  }

  function jump(instance: Parameters<OnMount>[0], row: number) {
    instance.revealLineInCenter(row);
    instance.setPosition({ lineNumber: row, column: 1 });
    instance.focus();
  }
  function save(asCopy: boolean) {
    if (!verified) return;
    if (
      onSave(
        { name: title, code, prompt: prompt.trim(), refreshMinutes, cards },
        asCopy,
      )
    )
      onClose();
  }
  function close() {
    if (draft === initial && !busy) {
      onClose();
      return;
    }
    modal.confirm({
      title: t(ns + "discard"),
      okText: t(ns + "discardOk"),
      cancelText: t(ns + "stay"),
      onOk: () => {
        stop();
        onClose();
      },
    });
  }
  return (
    <Drawer
      open
      placement="right"
      width="100vw"
      closable={false}
      title={null}
      styles={{ body: { padding: 0, overflow: "hidden" } }}
      onClose={close}
    >
      <div className={styles.studio}>
        <header className={styles.header}>
          <div className={styles.brand}>
            <Button
              type="text"
              size="small"
              icon={<X size={17} />}
              aria-label={t("common.close")}
              onClick={close}
            />
            <PanelsTopLeft size={17} />
            <strong>{t(ns + "title")}</strong>
            <Input
              variant="borderless"
              value={name}
              aria-label={t(ns + "name")}
              placeholder={t(ns + "name")}
              maxLength={60}
              disabled={busy}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            />
          </div>
          <div className={styles.actions}>
            {previous && (
              <Button
                size="small"
                type="text"
                icon={<Undo2 size={14} />}
                disabled={busy}
                onClick={() => {
                  setPrevious(draft);
                  setDraft(previous);
                  run();
                }}
              >
                {t(ns + "previous")}
              </Button>
            )}
            {editing && (
              <Button
                disabled={!verified}
                icon={<ClipboardCopy size={14} />}
                onClick={() => save(true)}
              >
                {t(ns + "copy")}
              </Button>
            )}
            <Button
              type="primary"
              disabled={!verified}
              onClick={() => save(false)}
            >
              {t(ns + (editing ? "apply" : "save"))}
            </Button>
          </div>
        </header>
        <div
          className={[styles.workspace, collapsed && styles.expanded]
            .filter(Boolean)
            .join(" ")}
        >
          {!collapsed && (
            <aside className={styles.sidebar}>
              <span className={styles.label}>
                <Terminal size={15} />
                {t(ns + "input")}
              </span>
              <Input.TextArea
                autoFocus
                aria-label={t(ns + "input")}
                value={prompt}
                maxLength={2400}
                autoSize={{ minRows: 4, maxRows: 8 }}
                disabled={busy}
                placeholder={t(ns + (code ? "editHint" : "example"))}
                onChange={(e) => {
                  setDraft({ ...draft, prompt: e.target.value });
                  setError("");
                }}
              />
              <div className={styles.controls}>
                <Button
                  type="primary"
                  icon={<Play size={14} />}
                  loading={busy}
                  disabled={
                    !prompt.trim() || tooLong || (!firstRead && missing)
                  }
                  onClick={() => void generate("write")}
                >
                  {t(ns + (code ? "revise" : "generating"))}
                </Button>
                {busy ? (
                  <Button onClick={stop}>{t(codeKey + "stop")}</Button>
                ) : (
                  mode === "mcp" && (
                    <Button
                      disabled={!prompt.trim()}
                      onClick={() => void generate("fetch")}
                    >
                      {t(ns + (firstRead ? "fetch" : "replace"))}
                    </Button>
                  )
                )}
              </div>
              <small>{t(ns + "privacy")}</small>
              <div className={styles.label}>{t(ns + "sources")}</div>
              <Segmented<Mode>
                block
                disabled={busy}
                value={mode}
                onChange={(value) =>
                  changeBinding({
                    mode: value,
                    ids: (value === "mcp" ? fetched : current).map((c) => c.id),
                  })
                }
                options={[
                  {
                    value: "current",
                    label: t(ns + (editing ? "bound" : "current")),
                    disabled: !current.length,
                  },
                  { value: "mcp", label: t(ns + "mcp") },
                  { value: "blank", label: t(ns + "blank") },
                ]}
              />
              <small>
                {t(
                  ns +
                    (blank
                      ? "blankHint"
                      : mode === "mcp"
                      ? firstRead
                        ? "mcpHint"
                        : "reuse"
                      : editing
                      ? "boundHint"
                      : "currentHint"),
                )}
              </small>
              {choices.length > 0 && (
                <>
                  <div className={styles.choices}>
                    <span>{t(ns + "selected", { count: cards.length })}</span>
                    <Button
                      size="small"
                      type="link"
                      disabled={busy}
                      onClick={() =>
                        changeBinding({
                          ids:
                            cards.length === choices.length
                              ? []
                              : choices.map((c) => c.id),
                        })
                      }
                    >
                      {t(
                        ns +
                          (cards.length === choices.length ? "clear" : "all"),
                      )}
                    </Button>
                  </div>
                  <div className={styles.tables}>
                    {choices.map((card) => {
                      const table = data[card.id],
                        ix = cards.indexOf(card);
                      return (
                        <div key={card.id} className={styles.table}>
                          <Checkbox
                            checked={ix >= 0}
                            disabled={busy}
                            onChange={(e) =>
                              changeBinding({
                                ids: e.target.checked
                                  ? [...ids, card.id]
                                  : ids.filter((id) => id !== card.id),
                              })
                            }
                          >
                            {ix >= 0 && <b>t{ix + 1}</b>}
                            {cardTitle(
                              card,
                              table?.title ?? t(page + card.type),
                            )}
                          </Checkbox>
                          {table && (
                            <small>
                              {table.source} ·{" "}
                              {t(ns + "rows", { count: table.rows.length })}
                            </small>
                          )}
                          {table && <small>{table.scope}</small>}
                          {table && (
                            <details>
                              <summary>
                                {t(ns + "referenceFields", {
                                  count: table.columns.length,
                                })}
                              </summary>
                              <span>{table.columns.join(" · ")}</span>
                            </details>
                          )}
                          {table?.warnings.map((warning, i) => (
                            <small key={i} className={styles.warning}>
                              {warning}
                            </small>
                          ))}
                        </div>
                      );
                    })}
                  </div>
                  {missing && (
                    <div className={styles.warning}>
                      {t(ns + (loading ? "loading" : "unavailable"))}
                    </div>
                  )}
                  {mode === "mcp" && cards.some((c) => !results[c.id]) && (
                    <Button
                      disabled={busy}
                      onClick={() => void generate("restore")}
                    >
                      {t(ns + "restore")}
                    </Button>
                  )}
                </>
              )}
              {mode === "mcp" &&
                draft.warnings.map((w, i) => (
                  <small key={i} className={styles.warning}>
                    {w}
                  </small>
                ))}
              {!blank && (
                <div className={styles.choices}>
                  <span>{t(page + "auto")}</span>
                  <Select
                    aria-label={t(page + "auto")}
                    value={refreshMinutes}
                    disabled={busy}
                    onChange={(value) =>
                      setDraft({ ...draft, refreshMinutes: value })
                    }
                    options={refreshOptions.map((minutes) => ({
                      value: minutes,
                      label: t(page + (minutes ? "every" : "manual"), {
                        minutes,
                      }),
                    }))}
                  />
                </div>
              )}
            </aside>
          )}
          <main className={styles.main}>
            <div className={styles.toolbar}>
              <div className={styles.controls}>
                <Button
                  type="text"
                  size="small"
                  icon={
                    collapsed ? (
                      <PanelLeftOpen size={16} />
                    ) : (
                      <PanelLeftClose size={16} />
                    )
                  }
                  aria-label={t(ns + (collapsed ? "expand" : "collapse"))}
                  onClick={() => setCollapsed(!collapsed)}
                />
                <Segmented<"preview" | "source">
                  size="small"
                  options={[
                    {
                      label: t(ns + "preview"),
                      value: "preview",
                      icon: <PanelsTopLeft size={14} />,
                    },
                    {
                      label: t(ns + "source"),
                      value: "source",
                      icon: <Braces size={14} />,
                    },
                  ]}
                  value={tab}
                  onChange={(value) => setTab(value)}
                />
              </div>
              <div className={styles.controls}>
                {verified && (
                  <span className={styles.ready}>
                    <Check size={15} />
                    {t(ns + "ready")}
                  </span>
                )}
                <Button
                  icon={<Play size={13} />}
                  size="small"
                  disabled={busy || !runnable}
                  onClick={run}
                >
                  {t(ns + "run")}
                </Button>
              </div>
            </div>
            {(error || tooLong) && (
              <Alert
                message={tooLong ? t(codeKey + "tooLong") : error}
                type="warning"
                showIcon
              />
            )}
            {attempt?.error && (
              <div className={styles.controls}>
                {line > 0 && (
                  <Button
                    size="small"
                    onClick={() => {
                      if (tab === "source" && editor.current)
                        jump(editor.current, line);
                      else {
                        jumpOnMount.current = line;
                        setTab("source");
                      }
                    }}
                  >
                    {t(codeKey + "line", { line })}
                  </Button>
                )}
                <Button
                  size="small"
                  disabled={busy || !runnable}
                  icon={<Wrench size={14} />}
                  onClick={() => void generate("fix")}
                >
                  {t(codeKey + "fix")}
                </Button>
              </div>
            )}
            {busy && (
              <div className={styles.pending} role="status">
                {t(ns + (pending === "read" ? "loading" : "working"))}
              </div>
            )}
            <div className={styles.canvas} hidden={tab !== "preview"}>
              {attempt && runnable ? (
                <BoardPageRuntime
                  key={attempt.id}
                  code={code}
                  title={title}
                  tables={tables}
                  onReady={(reason, diagnostic) =>
                    setAttempt((old) =>
                      old?.id === attempt.id &&
                      (old.error !== (reason ?? undefined) ||
                        old.diagnostic !== diagnostic ||
                        old.verified !==
                          (reason === null ? revision : undefined))
                        ? {
                            id: old.id,
                            error: reason ?? undefined,
                            diagnostic,
                            verified: reason === null ? revision : undefined,
                          }
                        : old,
                    )
                  }
                />
              ) : (
                <div className={styles.empty}>
                  <PanelsTopLeft size={42} />
                  <h2>{code ? t(ns + "noPreview") : t(ns + "emptyTitle")}</h2>
                  <p>
                    {code && missing ? t(ns + "unavailable") : t(ns + "help")}
                  </p>
                  {!code && <small>{t(ns + "emptyHint")}</small>}
                </div>
              )}
            </div>
            {tab === "source" && (
              <div className={styles.script}>
                <details>
                  <summary>{t(ns + "reference")}</summary>
                  <code>
                    function render(&#123; tables, width, dark, state, event,
                    title &#125;)
                  </code>
                  <p>{t(ns + "api")}</p>
                  <p>{t(ns + "events")}</p>
                </details>
                <div className={styles.monaco}>
                  <Suspense fallback={t("common.loading")}>
                    <Monaco
                      height="100%"
                      language="javascript"
                      value={code}
                      theme={isDark ? "vs-dark" : "light"}
                      onChange={(v) => {
                        if (v !== code) changeBinding({ code: v ?? "" });
                      }}
                      loading={t("common.loading")}
                      onMount={(instance) => {
                        editor.current = instance;
                        if (jumpOnMount.current)
                          jump(instance, jumpOnMount.current);
                        jumpOnMount.current = undefined;
                        instance.onDidDispose(() => {
                          if (editor.current === instance)
                            editor.current = undefined;
                        });
                      }}
                      options={{
                        ariaLabel: t(ns + "sourceCode"),
                        readOnly: busy,
                        wordWrap: "on",
                        fontSize: 13,
                        tabSize: 2,
                        automaticLayout: true,
                        minimap: { enabled: false },
                        scrollBeyondLastLine: false,
                      }}
                    />
                  </Suspense>
                </div>
              </div>
            )}
          </main>
        </div>
      </div>
    </Drawer>
  );
}
