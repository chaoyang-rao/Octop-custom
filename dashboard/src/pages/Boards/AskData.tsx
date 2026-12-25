import { Button, Checkbox, Drawer, Input, Spin } from "antd";
import { ArrowUp, Link2, Pin } from "lucide-react";
import { PromptIcon } from "./boardIcons";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import ReportToSelf from "./ReportToSelf";
import { askBoard } from "../../api/modules/boards";
import { parseApiError } from "../../utils/apiError";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import { CopyResult } from "./SmartCard";
import type { Board, BoardPoint, BoardTable } from "./types";
import styles from "./Smart.module.less";

const key = "boards.smart.";
type Props = {
  point: BoardPoint & { cardId: string };
  board: Board;
  datasets: Record<string, BoardTable>;
  onClose: () => void;
  onLink?: () => void;
  onPin?: (cardId: string, prompt: string) => void;
};
type Turn = { role: "user" | "assistant"; text: string; warnings?: string[] };

export default function AskData({
  point,
  board,
  datasets,
  onClose,
  onLink,
  onPin,
}: Props) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const bound = board.cards.find((c) => c.id === point.cardId)?.smart
    ?.sourceIds[0];
  const sourceId = bound ?? point.cardId;
  const table = datasets[sourceId];
  const initial = useRef(table);
  const valid =
    !!table &&
    table.fetchedAt === initial.current?.fetchedAt &&
    table.scope === initial.current.scope &&
    table.title === initial.current.title;
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState<Turn[]>([]);
  const [loading, setLoading] = useState(false);
  const [lookup, setLookup] = useState(false);
  const [error, setError] = useState("");
  const controller = useRef<AbortController>();
  const reply = useRef<HTMLDivElement>(null);
  const last = messages[messages.length - 2];
  function cancel() {
    controller.current?.abort();
    controller.current = undefined;
    setLoading(false);
  }
  useEffect(() => {
    if (!valid) cancel();
    return () => controller.current?.abort();
  }, [valid]);
  useEffect(() => {
    reply.current?.scrollIntoView?.({ block: "nearest" });
  }, [messages.length, loading]);
  async function send() {
    const prompt = input.trim();
    if (!prompt || !valid || controller.current) return;
    const running = new AbortController();
    controller.current = running;
    setLoading(true);
    setError("");
    try {
      const result = await askBoard(
        prompt,
        [table],
        running.signal,
        point,
        messages.slice(-6),
        lookup,
      );
      if (running.signal.aborted) return;
      setMessages((prev) => [
        ...prev,
        { role: "user", text: prompt },
        { role: "assistant", text: result.answer, warnings: result.warnings },
      ]);
      setLookup(false);
      setInput("");
    } catch (e) {
      if (!running.signal.aborted)
        setError(parseApiError(e)?.message ?? t(key + "failed"));
    } finally {
      if (controller.current === running) {
        controller.current = undefined;
        setLoading(false);
      }
    }
  }
  return (
    <Drawer
      open
      width="min(475px,100vw)"
      onClose={onClose}
      title={
        <div className={styles.inline}>
          <PromptIcon size={17} />
          {t(key + "ask")}
        </div>
      }
      styles={{ body: { padding: 16 }, footer: { padding: "10px 16px 16px" } }}
      footer={
        valid && (
          <div className={styles.input}>
            <Checkbox
              checked={lookup}
              disabled={loading}
              onChange={(e) => setLookup(e.target.checked)}
            >
              {t(key + "lookup")}
            </Checkbox>
            {lookup && (
              <span className={styles.secondary}>{t(key + "lookupHint")}</span>
            )}
            <div className={styles.inline}>
              <Input.TextArea
                aria-label={t(key + "question")}
                autoFocus
                autoSize={{ minRows: 2, maxRows: 6 }}
                placeholder={t(key + "askPlaceholder")}
                disabled={loading}
                maxLength={1200}
                value={input}
                onChange={(event) => setInput(event.target.value)}
                onPressEnter={(event) => {
                  if (!event.nativeEvent.isComposing && !event.shiftKey) {
                    event.preventDefault();
                    void send();
                  }
                }}
              />
              {loading ? (
                <Button onClick={cancel}>{t(key + "cancel")}</Button>
              ) : (
                <Button
                  type="primary"
                  icon={<ArrowUp size={14} />}
                  disabled={!input.trim()}
                  onClick={() => void send()}
                >
                  {t(key + "send")}
                </Button>
              )}
            </div>
          </div>
        )
      }
    >
      {!valid ? (
        <span role="alert">{t(key + "pointMissing")}</span>
      ) : (
        <div className={styles.chat}>
          <div className={styles.context}>
            <span>
              {table.title} · {point.field}
            </span>
            <strong>{point.value ?? t(key + "noValue")}</strong>
            {point.row && (
              <div className={styles.row}>
                {Object.entries(point.row)
                  .filter(([field, v]) => field !== point.field && v != null)
                  .map(([field, value]) => (
                    <span key={field}>
                      {field} {value}
                    </span>
                  ))}
              </div>
            )}
            <div className={styles.secondary}>
              {table.source} · {point.scope || table.scope}
            </div>
            <time className={styles.secondary} dateTime={table.fetchedAt}>
              {t("boards.page.updated")}{" "}
              {formatServerIsoDateTime(table.fetchedAt, timezone)}
            </time>
            {table.warnings.map((text, i) => (
              <div key={i} className={styles.warning}>
                {text}
              </div>
            ))}
            {onLink && (
              <Button size="small" icon={<Link2 size={14} />} onClick={onLink}>
                {t(key + "link")}
              </Button>
            )}
          </div>
          {!messages.length && (
            <>
              <div className={styles.secondary}>{t(key + "askIntro")}</div>
              <div className={styles.templates}>
                {["explain", "compare", "next"].map((id) => (
                  <Button
                    key={id}
                    size="small"
                    disabled={loading}
                    onClick={() => setInput(t(key + id))}
                  >
                    {t(key + id)}
                  </Button>
                ))}
              </div>
            </>
          )}
          <div role="log" className={styles.chat}>
            {messages.map((turn, i) => (
              <div className={styles[turn.role]} key={i}>
                <small>{t(key + turn.role)}</small>
                <div className={styles.answer}>{turn.text}</div>
                {turn.role === "assistant" && (
                  <ReportToSelf
                    text={[turn.text, ...(turn.warnings ?? [])].join("\n")}
                  />
                )}
                {turn.warnings?.map((warning, j) => (
                  <div className={styles.warning} key={j}>
                    {warning}
                  </div>
                ))}
              </div>
            ))}
            {loading && (
              <div className={styles.inline} role="status">
                <Spin size="small" />
                {t(key + "running")}
              </div>
            )}
            {error && (
              <div role="alert" className={styles.warning}>
                {error}
              </div>
            )}
          </div>
          {!loading && last && onPin && (
            <div className={styles.templates}>
              <CopyResult text={messages[messages.length - 1].text} />
              <Button
                size="small"
                type="text"
                icon={<Pin size={14} />}
                title={t(key + "pinHint")}
                onClick={() => onPin(sourceId, last.text)}
              >
                {t(key + "pin")}
              </Button>
            </div>
          )}
          <div ref={reply} />
        </div>
      )}
    </Drawer>
  );
}
