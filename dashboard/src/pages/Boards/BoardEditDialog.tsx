import { App, Button, Drawer, Input, Select, Spin } from "antd";
import { ArrowUp, ArrowUpRight, SlidersHorizontal, Undo2 } from "lucide-react";
import { useEffect, useRef, useState, type ComponentRef } from "react";
import { useTranslation } from "react-i18next";
import { Link, useLocation } from "react-router-dom";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { wantsBoardMonitor } from "../Chat/utils/boardEdit";
import MonitorConversation from "./MonitorConversation";
import { resolveVisualSpans } from "./boardLayout";
import { cardTitle } from "./BoardData";
import DynamicData from "./DynamicData";
import type { BoardCard } from "./types";
import { useBoardEdit } from "./useBoardEdit";
import styles from "./BoardEditDialog.module.less";

const labels = "boards.edit.";
const page = "boards.page.";

interface Props {
  initialPrompt?: string;
  initialBoardId?: string;
  initialCardId?: string;
  onClose: () => void;
}

export default function BoardEditDialog({
  initialPrompt,
  initialBoardId,
  initialCardId,
  onClose,
}: Props) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const { message } = App.useApp();
  const [monitorPrompt, setMonitorPrompt] = useState<string>();
  const location = useLocation();
  const edit = useBoardEdit({ initialPrompt, initialBoardId, initialCardId });
  const { board, busy, messages, preview, focusId } = edit;
  const [prompt, setPrompt] = useState("");
  const input = useRef<ComponentRef<typeof Input.TextArea>>(null);
  const latest = useRef<HTMLDivElement>(null);
  const target = preview?.board ?? board;
  const cards = target?.cards ?? [];
  const spans = resolveVisualSpans(cards, true);
  const changed = new Set(preview?.changedIds);
  const title = (card: BoardCard) => cardTitle(card, t(page + card.type));
  function send() {
    if (!prompt.trim() || busy || !board) return;
    if (wantsBoardMonitor(prompt, true)) {
      if (preview) message.info(t("boards.monitorChat.unsaved"));
      else setMonitorPrompt(prompt.trim());
      return;
    }
    void edit.send(prompt.trim());
    setPrompt("");
  }
  useEffect(() => {
    if (messages.length > 2)
      latest.current?.scrollIntoView?.({ block: "start" });
    if (!busy) input.current?.focus({ preventScroll: true });
  }, [busy, messages.length]);

  if (monitorPrompt && board)
    return (
      <MonitorConversation
        board={board}
        initialCardId={focusId}
        initialPrompt={monitorPrompt}
        onClose={onClose}
      />
    );
  return (
    <Drawer
      open
      width="min(540px,100vw)"
      title={
        <div className={styles.heading}>
          <SlidersHorizontal size={16} />
          {t(labels + "title")}
        </div>
      }
      onClose={onClose}
      styles={{ body: { padding: 0 }, footer: { padding: "12px 16px" } }}
      footer={
        <div className={styles.composer}>
          {preview && !busy && (
            <div className={styles.confirm}>
              <Button onClick={edit.discard}>{t(page + "cancel")}</Button>
              <Button type="primary" onClick={edit.apply}>
                {t(labels + "apply")}
              </Button>
            </div>
          )}
          {edit.canUndo && !preview && !busy && (
            <div className={styles.confirm}>
              <Button
                size="small"
                type="text"
                icon={<Undo2 size={14} />}
                onClick={edit.undo}
              >
                {t(labels + "undo")}
              </Button>
              {location.pathname !== "/boards" && (
                <Link
                  to="/boards"
                  onClick={onClose}
                  className={styles.openBoard}
                >
                  {t(page + "title")}
                  <ArrowUpRight size={14} />
                </Link>
              )}
            </div>
          )}
          <div className={styles.input}>
            <Input.TextArea
              autoFocus
              ref={input}
              autoSize={{ minRows: 2, maxRows: 5 }}
              aria-label={t(labels + "prompt")}
              placeholder={t(labels + (preview ? "continue" : "placeholder"))}
              value={prompt}
              maxLength={1200}
              disabled={!board || busy}
              onChange={(event) => setPrompt(event.target.value)}
              onPressEnter={(event) => {
                if (!event.nativeEvent.isComposing && !event.shiftKey) {
                  event.preventDefault();
                  send();
                }
              }}
            />
            {busy ? (
              <Button onClick={edit.cancelRequest}>{t(labels + "stop")}</Button>
            ) : (
              <Button
                type="primary"
                icon={<ArrowUp size={15} />}
                disabled={!prompt.trim() || !board}
                onClick={send}
              >
                {t(labels + "send")}
              </Button>
            )}
          </div>
        </div>
      }
    >
      <div className={styles.controls}>
        <Select
          aria-label={t(labels + "target")}
          value={board?.id}
          options={edit.boards.map((b) => ({ label: b.name, value: b.id }))}
          showSearch
          optionFilterProp="label"
          disabled={busy || !!preview}
          onChange={(id) => {
            setPrompt("");
            edit.selectBoard(id);
          }}
        />
        <Select
          aria-label={t(labels + "chooseCard")}
          value={focusId ?? ""}
          showSearch
          optionFilterProp="label"
          disabled={busy || !cards.length}
          options={[
            { value: "", label: t(labels + "whole") },
            ...cards.map((card, index) => ({
              value: card.id,
              label: index + 1 + ". " + title(card),
            })),
          ]}
          onChange={(id) => edit.selectCard(id || undefined)}
        />
      </div>
      <div className={styles.content}>
        {!messages.length && !busy && (
          <div className={styles.intro}>
            <span>{t(labels + "guide")}</span>
            {cards.length > 0 && (
              <div>
                {["move", "chart", "query"].map((kind) => (
                  <Button
                    key={kind}
                    size="small"
                    onClick={() => {
                      const example = focusId
                        ? "single" + kind[0].toUpperCase() + kind.slice(1)
                        : kind;
                      setPrompt(t(labels + example + "Prompt"));
                      input.current?.focus();
                    }}
                  >
                    {t(labels + kind)}
                  </Button>
                ))}
              </div>
            )}
          </div>
        )}
        <div role="log" className={styles.log}>
          {messages.map((message, i) => (
            <div
              key={i}
              ref={i === messages.length - 1 ? latest : null}
              className={
                message.role === "user" ? styles.user : styles.assistant
              }
            >
              <span>
                {t(labels + (message.role === "user" ? "you" : "assistant"))}
              </span>
              <div>{message.text}</div>
            </div>
          ))}
        </div>
        {busy && (
          <div role="status" className={styles.pending}>
            <Spin size="small" />
            {t(labels + "pending")}
          </div>
        )}
        {preview && preview.changes.length > 0 && (
          <ul className={styles.changes}>
            {preview.changes.map((change, i) => (
              <li key={i}>{change}</li>
            ))}
          </ul>
        )}
        {target && (
          <div>
            <div className={styles.summary}>
              <strong>{preview ? t(labels + "layout") : target.name}</strong>
              <span>
                {t("boards.dynamic.cardCount", { count: cards.length })}
              </span>
              <span>
                {t(page + (target.refreshMinutes ? "every" : "manual"), {
                  minutes: target.refreshMinutes,
                })}
              </span>
            </div>
            {preview && changed.size > 0 && (
              <span className={styles.note}>{t(labels + "highlight")}</span>
            )}
            {cards.length ? (
              <div className={styles.layout}>
                {cards.map((card, i) => (
                  <button
                    key={card.id}
                    type="button"
                    style={{ gridColumn: "span " + spans[i] }}
                    aria-pressed={focusId === card.id}
                    disabled={busy}
                    className={
                      changed.has(card.id) ? styles.changed : undefined
                    }
                    onClick={() =>
                      edit.selectCard(focusId === card.id ? undefined : card.id)
                    }
                  >
                    <strong>
                      {i + 1}. {title(card)}
                    </strong>
                    <span>
                      {t(page + card.type)} · {t(page + "width" + card.width)}
                    </span>
                  </button>
                ))}
              </div>
            ) : (
              <span className={styles.note}>{t(labels + "empty")}</span>
            )}
          </div>
        )}
        {preview &&
          cards.map(
            (card) =>
              preview.samples[card.id] && (
                <div key={card.id} className={styles.sample}>
                  <strong>{title(card)}</strong>
                  <DynamicData
                    key={preview.samples[card.id].recipe}
                    data={preview.samples[card.id]}
                    type={card.type}
                    timeZone={timeZone}
                    onExpanded={(next) => edit.expandSample(card.id, next)}
                  />
                </div>
              ),
          )}
      </div>
    </Drawer>
  );
}
