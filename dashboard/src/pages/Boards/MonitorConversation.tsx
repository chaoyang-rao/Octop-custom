import { Alert, Button, Drawer, Input, Select, Spin } from "antd";
import { ArrowUp } from "lucide-react";
import { PromptIcon } from "./boardIcons";
import {
  Fragment,
  useEffect,
  useRef,
  useState,
  type ComponentRef,
} from "react";
import { useTranslation } from "react-i18next";
import { boardMonitorsApi as api } from "../../api/modules/boardMonitors";
import type {
  MonitorInput,
  MonitorProposal,
} from "../../api/types/boardMonitors";
import { parseApiError } from "../../utils/apiError";
import { formulaLabel, monitorSources } from "./MonitorSources";
import { useBoards } from "./model";
import type { Board } from "./types";
import chat from "./BoardEditDialog.module.less";
import styles from "./MonitorConversation.module.less";

const key = "boards.monitorChat.";
const metric = "boards.monitor.";
const edit = "boards.edit.";

type Props = {
  board: Board;
  initialPrompt?: string;
  initialCardId?: string;
  initialMonitorId?: string;
  onClose: () => void;
};
type Turn = { role: "user" | "assistant"; text: string; local?: boolean };
type Step =
  | "idle"
  | "planning"
  | "draft"
  | "retrying"
  | "saving"
  | "saved"
  | "conflict";

function Review({
  input,
  previous,
  reading,
  saved,
}: MonitorProposal & { input: MonitorInput; saved: boolean }) {
  const { t } = useTranslation();
  function describe(rule: MonitorInput) {
    const unit = rule.unit;
    const alert = rule.comparison !== "none";
    return {
      [metric + "card"]: rule.cardTitle,
      [metric + "name"]: rule.name,
      [metric + "formula"]: formulaLabel(rule, t),
      [metric + "dimension"]:
        rule.filter && rule.filter.field + " = " + rule.filter.value,
      [metric + "definition"]: rule.definition,
      "boards.page.unit": unit,
      [metric + "target"]: rule.target != null ? rule.target + unit : undefined,
      [key + "schedule"]:
        (rule.enabled ? t("common.enabled") : t(metric + "paused")) +
        " · " +
        t("boards.page.every", { minutes: rule.intervalMinutes }),
      [key + "condition"]: alert
        ? [
            t(metric + rule.comparison) + " " + rule.threshold + unit,
            t(metric + "times", { count: rule.consecutive }),
          ].join(" · ")
        : t(key + "off"),
      [key + "recovery"]: alert
        ? t(rule.notifyRecovery ? "common.enabled" : key + "off")
        : undefined,
    };
  }
  const before = previous && describe(previous);
  return (
    <section className={styles.review}>
      <div className={styles.heading}>
        <strong>
          {t(edit + "assistant")} ·{" "}
          {t(
            saved
              ? input.enabled
                ? "common.enabled"
                : metric + "paused"
              : key + (previous ? "update" : "create"),
          )}
        </strong>
        {reading?.value != null && !reading.error && (
          <output>
            {t(metric + "previewValue")}
            <strong>
              {reading.value}
              {input.unit}
            </strong>
          </output>
        )}
      </div>
      {input.enabled && (reading?.error || reading?.value == null) && (
        <Alert
          showIcon
          type="warning"
          message={reading?.error || t(key + "unavailable")}
        />
      )}
      <dl>
        {Object.entries(describe(input)).map(([label, value]) => {
          const old = before?.[label];
          if (!value && !old) return null;
          return (
            <Fragment key={label}>
              <dt>{t(label)}</dt>
              <dd>
                {old && value !== old && <del>{old}</del>}
                {value || "—"}
              </dd>
            </Fragment>
          );
        })}
      </dl>
      <div className={chat.note}>{t(metric + "scope")}</div>
      {input.enabled && input.comparison !== "none" && (
        <div className={chat.note}>{t(metric + "delivery")}</div>
      )}
    </section>
  );
}

// API previews omit null optionals. The field order is fixed by MonitorInput.
function signature(input?: MonitorInput) {
  return JSON.stringify(input, (_, value) => value ?? undefined);
}

export default function MonitorConversation({
  board,
  initialPrompt,
  initialCardId,
  initialMonitorId,
  onClose,
}: Props) {
  const { t } = useTranslation();
  const [state] = useBoards();
  const current = state.boards.find((b) => b.id === board.id);
  const sources = current ? monitorSources(current, {}, t) : [];
  const [focusId, setFocusId] = useState(initialCardId);
  const [prompt, setPrompt] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [proposal, setProposal] = useState<MonitorProposal>();
  const [step, setStep] = useState<Step>("idle");
  const [error, setError] = useState("");
  const inputRef = useRef<ComponentRef<typeof Input.TextArea>>(null);
  const latest = useRef<HTMLDivElement>(null);
  const running = useRef<AbortController>();
  const saving = step === "saving";
  const busy = saving || step === "planning" || step === "retrying";
  const monitorId = proposal?.monitorId ?? initialMonitorId;
  const input = proposal?.input;
  const reading = proposal?.reading;
  const conflict =
    step === "conflict" ||
    !current ||
    (!!focusId && !sources.some((s) => s.id === focusId)) ||
    (!!input &&
      (input.boardId !== current.id ||
        !sources.some(
          (s) =>
            s.id === input.cardId &&
            (s.recipe || "") === (input.recipe || "") &&
            s.metrics.join(",") === input.metrics.join(","),
        )));
  const ready = step === "draft" && !conflict && !!input;
  const needsReading =
    input?.enabled && (reading?.value == null || !!reading.error);
  const showReview =
    input && step !== "planning" && step !== "idle" && !conflict;

  function cancel() {
    running.current?.abort();
    running.current = undefined;
    setStep("idle");
  }

  async function save() {
    if (!ready || !input || needsReading || running.current) return;
    const ctrl = new AbortController();
    running.current = ctrl;
    setStep("saving");
    setError("");
    setPrompt("");
    try {
      const result = await api.save(input, monitorId, proposal.previous);
      window.dispatchEvent(new Event("octop:board-notice"));
      setProposal({ ...proposal, monitorId: result.id, previous: input });
      setStep("saved");
    } catch (err) {
      const failure = parseApiError(err);
      if (
        failure?.code === "ENTERPRISE_RESOURCE_CONFLICT" ||
        failure?.code === "NOT_FOUND"
      ) {
        setStep("conflict");
      } else {
        setStep("draft");
        setError(failure?.message || t(metric + "failed"));
      }
    } finally {
      running.current = undefined;
    }
  }

  async function recalculate() {
    if (!ready || !input || running.current) return;
    const ctrl = new AbortController();
    running.current = ctrl;
    setStep("retrying");
    setError("");
    try {
      const reading = await api.preview(input);
      if (!ctrl.signal.aborted) setProposal({ ...proposal, reading });
    } catch {
      if (!ctrl.signal.aborted) setError(t(key + "unavailable"));
    } finally {
      if (running.current === ctrl) {
        running.current = undefined;
        setStep("draft");
      }
    }
  }

  async function send(raw: string) {
    const text = raw.trim();
    if (!text || !current || !sources.length || running.current || conflict)
      return;
    if (
      ready &&
      (/^(?:确认保存|确认应用|confirm(?: and save)?)[。！!]?$/i.test(text) ||
        (input?.enabled && /^确认启用[。！!]?$/.test(text)))
    ) {
      if (!needsReading) await save();
      return;
    }
    const ctrl = new AbortController();
    running.current = ctrl;
    setStep("planning");
    setPrompt("");
    setError("");
    // Keep previous previews readable without sending rendered values to the model.
    setTurns((list) => {
      const history = [...list];
      if (showReview && input) {
        const condition =
          input.comparison === "none"
            ? t(key + "off")
            : t(metric + input.comparison) + " " + input.threshold + input.unit;
        const state =
          step === "saved"
            ? t(input.enabled ? "common.enabled" : metric + "paused")
            : t(metric + "preview");
        history.push({
          role: "assistant",
          text: [state, input.name, condition].join(" · "),
          local: true,
        });
      }
      return [...history, { role: "user", text }];
    });
    try {
      const next = await api.plan(
        {
          boardId: current.id,
          boardName: current.name,
          cards: sources.map(({ id, title, metrics, recipe }) => ({
            id,
            title,
            metrics,
            recipe,
            position: current.cards.findIndex((c) => c.id === id) + 1,
          })),
          focusId,
          monitorId,
          draft: input,
          prompt: text,
          history: turns
            .filter((turn) => !turn.local)
            .slice(-6)
            .map((turn) => turn.text.slice(0, 1200)),
        },
        ctrl.signal,
      );
      if (ctrl.signal.aborted) return;
      const question = next.question;
      if (question) {
        setStep("idle");
        setTurns((list) => [...list, { role: "assistant", text: question }]);
      } else if (!next.input) {
        setStep("idle");
        setError(t(key + "failed"));
      } else if (
        (monitorId && monitorId !== next.monitorId) ||
        !!next.monitorId !== !!next.previous ||
        (proposal?.previous &&
          signature(proposal.previous) !== signature(next.previous))
      ) {
        setStep("conflict");
      } else {
        setProposal(next);
        setStep("draft");
      }
    } catch (err) {
      if (!ctrl.signal.aborted) {
        const failure = parseApiError(err);
        if (
          failure?.code === "NOT_FOUND" ||
          failure?.code === "ENTERPRISE_RESOURCE_CONFLICT"
        ) {
          setStep("conflict");
        } else {
          setError(failure?.message || t(key + "failed"));
          setStep("idle");
          setPrompt(text);
        }
      }
    } finally {
      if (running.current === ctrl) running.current = undefined;
    }
  }

  const start = useRef(() => initialPrompt && send(initialPrompt));
  useEffect(() => {
    // Defer the handoff so a StrictMode remount does not run the query twice.
    const timer = window.setTimeout(() => void start.current(), 0);
    return () => {
      window.clearTimeout(timer);
      running.current?.abort();
    };
  }, []);
  useEffect(() => {
    if (turns.length) latest.current?.scrollIntoView?.({ block: "start" });
    if (!busy) inputRef.current?.focus({ preventScroll: true });
  }, [turns.length, busy]);

  return (
    <Drawer
      open
      width="min(530px, 100vw)"
      onClose={saving ? undefined : onClose}
      closable={!saving}
      title={
        <div className={chat.heading}>
          <PromptIcon size={17} />
          {t(key + "title")}
        </div>
      }
      styles={{ body: { padding: 0 }, footer: { padding: "12px 16px" } }}
      footer={
        <div className={chat.composer}>
          <div className={chat.confirm}>
            <Button onClick={onClose} disabled={saving}>
              {t(edit + "close")}
            </Button>
            {ready && needsReading && (
              <Button onClick={() => void recalculate()}>
                {t(key + "retry")}
              </Button>
            )}
            {(ready || saving) && (
              <Button
                type="primary"
                loading={saving}
                disabled={!!needsReading || !!prompt.trim()}
                onClick={() => void save()}
              >
                {t(key + "confirm")}
              </Button>
            )}
          </div>
          {!conflict && sources.length > 0 && (
            <div className={chat.input}>
              <Input.TextArea
                autoFocus
                ref={inputRef}
                value={prompt}
                maxLength={1200}
                aria-label={t(key + "prompt")}
                autoSize={{ minRows: 2, maxRows: 5 }}
                placeholder={t(key + (input ? "followUp" : "placeholder"))}
                disabled={busy}
                onChange={(e) => setPrompt(e.target.value)}
                onPressEnter={(e) => {
                  if (!e.nativeEvent.isComposing && !e.shiftKey) {
                    e.preventDefault();
                    void send(prompt);
                  }
                }}
              />
              {step === "planning" ? (
                <Button onClick={cancel}>{t(edit + "stop")}</Button>
              ) : (
                <Button
                  icon={<ArrowUp size={15} />}
                  type="primary"
                  disabled={busy || !prompt.trim()}
                  onClick={() => void send(prompt)}
                >
                  {t(edit + "send")}
                </Button>
              )}
            </div>
          )}
        </div>
      }
    >
      <div className={styles.context}>
        <strong>{current?.name ?? board.name}</strong>
        {!initialMonitorId && sources.length > 0 && (
          <Select
            aria-label={t(metric + "card")}
            showSearch
            optionFilterProp="label"
            disabled={busy || !!input}
            value={input?.cardId ?? focusId ?? ""}
            options={[
              { value: "", label: t(key + "auto") },
              ...sources.map((s) => ({ value: s.id, label: s.label })),
            ]}
            onChange={(id) => setFocusId(id || undefined)}
          />
        )}
      </div>
      <div className={chat.content}>
        {!conflict && !sources.length && (
          <Alert type="info" showIcon message={t("boards.smart.none")} />
        )}
        {!conflict && sources.length > 0 && !turns.length && (
          <div className={chat.intro}>
            {t(key + "guide")}
            <div>
              <Button
                size="small"
                className={styles.example}
                onClick={() => setPrompt(t(key + "example"))}
              >
                {t(key + "example")}
              </Button>
            </div>
          </div>
        )}
        <div role="log" className={chat.log}>
          {turns.map(({ role, text }, i) => (
            <div
              key={i}
              className={chat[role]}
              ref={i === turns.length - 1 ? latest : null}
            >
              <span>{t(edit + (role === "user" ? "you" : "assistant"))}</span>
              <div>{text}</div>
            </div>
          ))}
        </div>
        {conflict ? (
          <Alert type="warning" showIcon message={t(key + "conflict")} />
        ) : (
          <>
            {busy && !saving && (
              <div role="status" className={chat.pending}>
                <Spin size="small" />
                {t(key + "pending")}
              </div>
            )}
            {error && <Alert type="warning" showIcon message={error} />}
            {showReview && (
              <Review {...proposal} input={input} saved={step === "saved"} />
            )}
            {step === "saved" ? (
              <Alert type="success" showIcon message={t(key + "saved")} />
            ) : (
              ready &&
              !needsReading && (
                <div className={chat.note}>{t(key + "draft")}</div>
              )
            )}
          </>
        )}
      </div>
    </Drawer>
  );
}
