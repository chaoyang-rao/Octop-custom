import {
  Alert,
  Button,
  Checkbox,
  Flex,
  Form,
  Input,
  Modal,
  Segmented,
  Select,
} from "antd";
import { Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { generateWidget } from "../../api/modules/boards";
import type { WidgetSpec } from "../../api/types/boardWidget";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import { parseApiError } from "../../utils/apiError";
import { ActionFields, type ActionTarget } from "./BoardActions";
import { cardTitle } from "./BoardData";
import GeneratedWidget from "./GeneratedWidget";
import CodeEditorPanel, { type CodeSource } from "./CodeEditorPanel";
import codeStyles from "./CodeEditorPanel.module.less";
import { newId, planBoard } from "./model";
import { tableFromQuery } from "./smartData";
import type { Board, BoardCard, BoardTable, SmartConfig } from "./types";
import styles from "./Smart.module.less";

const key = "boards.smart.";
const page = "boards.page.";
type Preview = { spec: WidgetSpec; recipe?: string; table?: BoardTable };
type Kind = "analysis" | "action" | "widget";
interface Props {
  kind: Kind;
  board: Board;
  card?: BoardCard;
  datasets: Record<string, BoardTable>;
  onSave: (next: BoardCard) => void;
  onCancel: () => void;
  initialPrompt?: string;
  initialCodeMode?: boolean;
  initialCardId?: string;
}

export default function SmartEditor({
  kind,
  board,
  card,
  datasets,
  onSave,
  onCancel,
  initialPrompt,
  initialCodeMode,
  initialCardId,
}: Props) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const cards = board.cards.filter((c) => c.id !== card?.id);
  const sources = cards.filter((c) => c.recipe || c.metrics.length);
  const options = (items: BoardCard[]) =>
    items.map((c) => ({
      value: c.id,
      label: board.cards.indexOf(c) + 1 + ". " + cardTitle(c, t(page + c.type)),
    }));
  const saved = card?.smart;
  const widget = kind === "widget";
  const [codeMode, setCodeMode] = useState(
    Boolean(initialCodeMode || saved?.code),
  );
  const coding = widget && codeMode;
  const [code, setCode] = useState(saved?.code ?? "");
  const [codeTitle, setCodeTitle] = useState("");
  const [codePrompt, setCodePrompt] = useState(
    saved?.prompt ?? initialPrompt ?? "",
  );
  const [codeSource, setCodeSource] = useState<CodeSource>();
  const [codeReady, setCodeReady] = useState(false);
  const [name, setName] = useState(card?.title ?? "");
  const [width, setWidth] = useState<BoardCard["width"]>(
    card?.width ?? (kind === "action" ? 1 : 2),
  );
  const [action, setAction] = useState<NonNullable<SmartConfig["action"]>>(
    saved?.action ?? "csv",
  );
  const [linked, setLinked] = useState<ActionTarget>({
    agentId: saved?.agentId,
    skill: saved?.skill,
    cronId: saved?.cronId,
    prompt: saved?.action === "expert" ? saved.prompt : "",
  });
  const [targetId, setTargetId] = useState(saved?.targetId ?? cards[0]?.id);
  const [auto, setAuto] = useState(saved?.auto ?? false);
  const [ids, setIds] = useState<string[]>(
    saved?.sourceIds.length
      ? saved.sourceIds
      : [initialCardId ?? sources[0]?.id].filter(Boolean),
  );
  const [query, setQuery] = useState(!!card?.recipe || !sources.length);
  const [prompt, setPrompt] = useState(
    saved?.prompt ??
      initialPrompt ??
      (kind === "analysis"
        ? t(key + "businessText")
        : kind === "action" && saved?.action === "report"
        ? t(key + "weeklyText")
        : ""),
  );
  const [preview, setPreview] = useState<Preview | undefined>(
    saved?.spec ? { spec: saved.spec, recipe: card?.recipe } : undefined,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const running = useRef<AbortController>();
  const bind =
    kind === "analysis" ||
    (kind === "action" && (action === "report" || action === "csv")) ||
    (widget && !query);
  const analysis =
    kind === "analysis" || (kind === "action" && action === "report");
  const current =
    widget && query
      ? preview?.table ?? (card && datasets[card.id])
      : datasets[ids[0]];
  const codeTable = query && codeSource ? codeSource.table : current;
  const codeRecipe = query
    ? codeSource?.recipe ?? preview?.recipe ?? card?.recipe
    : undefined;
  const canSaveWidget = coding
    ? codeReady &&
      !!codeTable?.rows.length &&
      !!code.trim() &&
      (!query || !!codeRecipe)
    : !!preview && !!current;
  const missing = bind && ids.some((id) => !sources.some((c) => c.id === id));
  const complete =
    (action !== "expert" ||
      !!(linked.agentId && (linked.skill || linked.prompt.trim()))) &&
    (action !== "automation" || !!(linked.agentId && linked.cronId)) &&
    (!bind || (ids.length > 0 && !missing)) &&
    (!analysis || !!prompt.trim()) &&
    (kind !== "action" ||
      action !== "jump" ||
      cards.some((c) => c.id === targetId));
  const heading = t(card ? key + "editing" : key + "new_" + kind, {
    kind: t(key + kind),
  });
  const fallback = coding
    ? codeTitle || t(key + kind)
    : widget
    ? preview?.spec.title ?? t(key + kind)
    : t(key + (kind === "action" ? action : kind));
  function resetPreview() {
    setPreview(undefined);
    setError("");
  }
  function cancel() {
    running.current?.abort();
    onCancel();
  }
  useEffect(() => {
    function hide() {
      if (document.hidden && widget) {
        running.current?.abort();
        setBusy(false);
        resetPreview();
        setCodeReady(false);
        setCodeSource((previous) => previous && { recipe: previous.recipe });
      }
    }
    document.addEventListener("visibilitychange", hide);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      running.current?.abort();
    };
  }, [widget]);
  async function generate() {
    if (busy || !prompt.trim()) return;
    const controller = new AbortController();
    running.current = controller;
    setBusy(true);
    resetPreview();
    try {
      let table = current;
      let recipe: string | undefined;
      if (query) {
        const plan = await planBoard(prompt.trim(), controller.signal);
        if (controller.signal.aborted) return;
        if (plan.previews.length !== 1) {
          setError(
            plan.previews.length
              ? t(key + "widgetMultiple")
              : plan.warnings.join(" ") || t(key + "widgetUnavailable"),
          );
          return;
        }
        const data = plan.previews[0];
        recipe = data.recipe;
        table = tableFromQuery(card?.id ?? "preview", data.title, data);
        table.warnings = [...new Set([...table.warnings, ...plan.warnings])];
      }
      if (!table?.rows.length) {
        setError(t(key + "unavailable"));
        return;
      }
      const spec = await generateWidget(
        prompt.trim(),
        table,
        controller.signal,
      );
      if (!controller.signal.aborted)
        setPreview({ spec, recipe, table: query ? table : undefined });
    } catch (e) {
      if (!controller.signal.aborted)
        setError(parseApiError(e)?.message || t(key + "generateFailed"));
    } finally {
      if (running.current === controller) setBusy(false);
    }
  }
  function save() {
    if (!complete || busy || (widget && !canSaveWidget)) return;
    const smart: SmartConfig = {
      sourceIds: bind ? ids : [],
      prompt: coding
        ? codePrompt.trim()
        : analysis || widget
        ? prompt.trim()
        : "",
    };
    if (kind === "analysis") smart.auto = auto;
    if (kind === "action") {
      smart.action = action;
      if (action === "jump") smart.targetId = targetId;
      if (action === "expert" || action === "automation")
        smart.agentId = linked.agentId;
      if (action === "expert") {
        smart.skill = linked.skill;
        smart.prompt = linked.prompt.trim();
      }
      if (action === "automation") smart.cronId = linked.cronId;
    }
    if (coding) smart.code = code;
    else if (widget) smart.spec = preview?.spec;
    const next: BoardCard = {
      id: card?.id ?? newId(),
      title: (name.trim() || fallback).slice(0, 60),
      type: kind,
      metrics: [],
      width,
      smart,
    };
    if (coding && codeRecipe) next.recipe = codeRecipe;
    else if (!coding && widget && preview?.recipe) next.recipe = preview.recipe;
    if (card?.height != null) next.height = card.height;
    onSave(next);
  }
  return (
    <Modal
      open
      width={coding ? 1130 : 600}
      centered={coding}
      styles={
        coding
          ? { body: { maxHeight: "calc(100dvh - 154px)", overflowY: "auto" } }
          : undefined
      }
      title={heading}
      onCancel={cancel}
      onOk={save}
      okText={t(page + "save")}
      cancelText={t(page + "cancel")}
      okButtonProps={{
        disabled: busy || !complete || (widget && !canSaveWidget),
      }}
    >
      <Form layout="vertical" className={styles.form} disabled={busy}>
        {widget && (
          <Form.Item>
            <Segmented
              block
              value={coding ? "code" : "visual"}
              onChange={(value) => {
                setCodeMode(value === "code");
                setCodeReady(false);
                if (value === "code" && !code && !codePrompt)
                  setCodePrompt(prompt);
              }}
              options={[
                { value: "visual", label: t("boards.code.visual") },
                { value: "code", label: t("boards.code.mode") },
              ]}
            />
          </Form.Item>
        )}
        <div className={coding ? codeStyles.settings : undefined}>
          <Form.Item label={t(key + "title")} htmlFor="smart-name">
            <Input
              id="smart-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              maxLength={60}
              placeholder={fallback}
            />
          </Form.Item>
          {kind === "action" && (
            <Form.Item
              label={t(key + "button")}
              htmlFor="smart-action"
              extra={t(key + action + "Hint")}
            >
              <Select
                id="smart-action"
                value={action}
                onChange={(value) => {
                  setAction(value);
                  setLinked({ prompt: "" });
                }}
                options={[
                  ...(saved?.action === "report" || saved?.action === "refresh"
                    ? [saved.action]
                    : []),
                  "csv",
                  "jump",
                  "expert",
                  "automation",
                ].map((value) => ({
                  value,
                  label: t(key + value),
                }))}
              />
            </Form.Item>
          )}
          {kind === "action" &&
            (action === "expert" || action === "automation") && (
              <ActionFields
                automation={action === "automation"}
                target={linked}
                setTarget={setLinked}
                onLeave={cancel}
              />
            )}
          {kind === "action" && action === "jump" && (
            <Form.Item label={t(key + "destination")} htmlFor="smart-jump">
              <Select
                id="smart-jump"
                value={targetId}
                onChange={setTargetId}
                showSearch
                optionFilterProp="label"
                options={options(cards)}
              />
            </Form.Item>
          )}
          {widget && (
            <Form.Item
              label={coding ? t("boards.code.source") : undefined}
              extra={!coding && query ? t(key + "queryHint") : undefined}
            >
              <Segmented
                block
                value={query ? "query" : "bind"}
                onChange={(v) => {
                  setQuery(v === "query");
                  setCodeReady(false);
                  resetPreview();
                }}
                options={[
                  {
                    value: "bind",
                    label: t(key + "bind"),
                    disabled: !sources.length,
                  },
                  { value: "query", label: t(key + "query") },
                ]}
              />
            </Form.Item>
          )}
          {bind && (
            <Form.Item
              label={t(key + "sources")}
              htmlFor="smart-sources"
              extra={
                !sources.length
                  ? t(key + "none")
                  : missing
                  ? t(key + "missing")
                  : undefined
              }
            >
              <Select<string | string[]>
                id="smart-sources"
                showSearch
                optionFilterProp="label"
                mode={widget ? undefined : "multiple"}
                value={widget ? ids[0] : ids}
                onChange={(v) => {
                  setIds(Array.isArray(v) ? v : [v]);
                  setCodeReady(false);
                  resetPreview();
                }}
                placeholder={t(key + "dataHint")}
                options={options(sources)}
              />
            </Form.Item>
          )}
        </div>
        {coding && (
          <CodeEditorPanel
            code={code}
            onCode={setCode}
            onTitle={setCodeTitle}
            prompt={codePrompt}
            onPrompt={setCodePrompt}
            table={codeTable}
            recipe={codeRecipe}
            query={query}
            onSource={setCodeSource}
            onReady={setCodeReady}
            onBusy={setBusy}
          />
        )}
        {((widget && !coding) || analysis) && (
          <Form.Item
            label={t(key + (widget ? "widgetPrompt" : "instruction"))}
            htmlFor="smart-instruction"
            extra={widget ? t(key + "widgetHint") : t(key + "askHint")}
          >
            {analysis && (
              <Flex wrap gap={5} className={styles.templates}>
                {["business", "weekly", "abnormal", "improve"].map((id) => (
                  <Button
                    size="small"
                    key={id}
                    onClick={() => setPrompt(t(key + id + "Text"))}
                  >
                    {t(key + id)}
                  </Button>
                ))}
              </Flex>
            )}
            <Input.TextArea
              id="smart-instruction"
              autoSize={{ minRows: 3, maxRows: 7 }}
              maxLength={1200}
              value={prompt}
              placeholder={widget ? t(key + "widgetExample") : undefined}
              onChange={(e) => {
                setPrompt(e.target.value);
                resetPreview();
              }}
            />
          </Form.Item>
        )}
        {kind === "analysis" && (
          <Form.Item extra={auto ? t(key + "autoHint") : undefined}>
            <Checkbox
              checked={auto}
              onChange={(e) => setAuto(e.target.checked)}
            >
              {t(key + "auto")}
            </Checkbox>
          </Form.Item>
        )}
        {widget && !coding && (
          <Form.Item>
            <Button
              loading={busy}
              icon={<Play size={14} />}
              disabled={!prompt.trim() || !complete}
              onClick={() => void generate()}
            >
              {t(key + (busy ? "generating" : "preview"))}
            </Button>
            {error && (
              <Alert
                className={styles.gap}
                type="warning"
                showIcon
                message={error}
              />
            )}
            {preview && current && (
              <div className={styles.preview}>
                <strong>{preview.spec.title}</strong>
                <GeneratedWidget spec={preview.spec} table={current} />
                <span>
                  {current.source} · {current.scope}
                </span>
                <time dateTime={current.fetchedAt}>
                  {t(page + "updated")}{" "}
                  {formatServerIsoDateTime(current.fetchedAt, timeZone)}
                </time>
                {current.warnings.map((w, i) => (
                  <span key={i}>{w}</span>
                ))}
                <small>{t(key + "widgetReady")}</small>
              </div>
            )}
          </Form.Item>
        )}
        <Form.Item label={t(page + "width")}>
          <Segmented
            block
            value={width}
            onChange={setWidth}
            options={([1, 2, 3] as const).map((value) => ({
              value,
              label: t(page + "width" + value),
            }))}
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}
