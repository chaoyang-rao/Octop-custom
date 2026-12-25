import {
  Alert,
  Button,
  Empty,
  Input,
  Modal,
  Popconfirm,
  Segmented,
  Select,
  Switch,
  Tag,
} from "antd";
import {
  Activity,
  BellRing,
  CircleCheck,
  CircleHelp,
  Clock3,
  PauseCircle,
  Plus,
  RefreshCw,
  SlidersHorizontal,
  TriangleAlert,
} from "lucide-react";
import { PromptIcon } from "./boardIcons";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { askBoard } from "../../api/modules/boards";
import { boardMonitorsApi } from "../../api/modules/boardMonitors";
import type { BoardMonitor, MonitorEvent } from "../../api/types/boardMonitors";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { parseApiError } from "../../utils/apiError";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import MonitorEditor from "./MonitorEditor";
import { formulaLabel, monitorSources } from "./MonitorSources";
import type { Board, BoardTable } from "./types";
import styles from "./MonitorCenter.module.less";

const key = "boards.monitor.";

function refreshNotices() {
  window.dispatchEvent(
    new CustomEvent("octop:board-notice", { detail: "monitor-center" }),
  );
}

const states = {
  normal: { Icon: CircleCheck, color: "success" },
  warning: { Icon: TriangleAlert, color: "warning" },
  alert: { Icon: BellRing, color: "error" },
  pending: { Icon: Clock3, color: "default" },
  unavailable: { Icon: CircleHelp, color: "warning" },
  paused: { Icon: PauseCircle, color: "default" },
};

function Status({
  monitor,
  inline = false,
}: {
  monitor: BoardMonitor;
  inline?: boolean;
}) {
  const { t } = useTranslation();
  const status = monitor.enabled ? monitor.status : "paused";
  const { Icon, color } = states[status];
  const label =
    status === "warning"
      ? t(key + "warning", {
          streak: monitor.streak,
          count: monitor.consecutive,
        })
      : t(key + status);
  return (
    <Tag color={color} bordered={!inline} icon={<Icon size={12} />}>
      {label}
    </Tag>
  );
}

function sourceTable(
  monitor: BoardMonitor,
  board: Board,
  datasets: Record<string, BoardTable>,
) {
  if (monitor.boardId !== board.id) return undefined;
  const card = board.cards.find((item) => item.id === monitor.cardId);
  const source =
    card?.type === "widget" && !card.recipe
      ? board.cards.find((item) => item.id === card.smart?.sourceIds[0])
      : card;
  return (
    (source && datasets[source.id]) || datasets[monitor.cardId] || undefined
  );
}

function snapshotText(
  event: MonitorEvent,
  monitor: BoardMonitor,
  fallback: string,
) {
  const value = event.value ?? null;
  const unit = event.unit || monitor.unit;
  return value == null ? fallback : `${value}${unit}`;
}

function Value({ monitor }: { monitor: BoardMonitor }) {
  const { t } = useTranslation();
  return (
    <>
      <strong>
        {monitor.value == null ? "—" : monitor.value + monitor.unit}
      </strong>
      {monitor.target != null && (
        <span className={styles.muted}>
          {t(key + "target")} {monitor.target}
          {monitor.unit}
        </span>
      )}
    </>
  );
}

export function MonitorStatus({
  monitors,
  onOpen,
}: {
  monitors: BoardMonitor[];
  onOpen: () => void;
}) {
  if (!monitors.length) return null;
  return (
    <div className={styles.chips}>
      {monitors.map((monitor) => (
        <button
          type="button"
          className={styles.chip}
          key={monitor.id}
          onClick={onOpen}
        >
          <Status monitor={monitor} inline />
          <span>{monitor.name}</span>
          <Value monitor={monitor} />
        </button>
      ))}
    </div>
  );
}

type Props = {
  board: Board;
  datasets: Record<string, BoardTable>;
  initialCardId?: string;
  initialEvents?: boolean;
  onClose: () => void;
  onChat?: (cardId?: string, rule?: BoardMonitor) => void;
  monitors: BoardMonitor[];
  failed?: boolean;
  reload: () => Promise<void>;
};

export default function MonitorCenter({
  board,
  datasets,
  initialCardId,
  initialEvents,
  failed,
  onClose,
  onChat,
  monitors,
  reload,
}: Props) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const sources = monitorSources(board, datasets, t);
  const [scope, setScope] = useState(initialCardId);
  const [tab, setTab] = useState(initialEvents ? "events" : "metrics");
  const [busy, setBusy] = useState<string>();
  const [error, setError] = useState("");
  const [quietStart, setQuietStart] = useState("");
  const [quietEnd, setQuietEnd] = useState("");
  const [answers, setAnswers] = useState<
    Record<string, Awaited<ReturnType<typeof askBoard>>>
  >({});
  const shown = scope
    ? monitors.filter((m) => m.boardId === board.id && m.cardId === scope)
    : monitors;
  const [editor, setEditor] = useState<BoardMonitor | "new" | undefined>(() =>
    !failed &&
    !initialEvents &&
    initialCardId &&
    !shown.length &&
    sources.some((s) => s.id === initialCardId)
      ? "new"
      : undefined,
  );
  const events = shown
    .flatMap((monitor) => monitor.events.map((event) => ({ event, monitor })))
    .sort((a, b) => Date.parse(b.event.at) - Date.parse(a.event.at));
  const unread = events.filter(({ event }) => !event.read).length;
  useEffect(() => {
    let active = true;
    void boardMonitorsApi
      .settings()
      .then((settings) => {
        if (!active) return;
        setQuietStart(settings.quietStart ?? "");
        setQuietEnd(settings.quietEnd ?? "");
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, []);

  async function run(id: string, action?: () => Promise<unknown>) {
    if (busy) return;
    setBusy(id);
    setError("");
    try {
      if (action) {
        await action();
        refreshNotices();
      }
      await reload();
    } catch (err) {
      setError(parseApiError(err)?.message || t(key + "failed"));
    } finally {
      setBusy(undefined);
    }
  }

  if (editor)
    return (
      <MonitorEditor
        board={board}
        sources={sources}
        existing={editor === "new" ? undefined : editor}
        initialCardId={scope}
        onCancel={() => setEditor(undefined)}
        onChat={
          onChat && editor === "new" ? (cardId) => onChat(cardId) : undefined
        }
        onSave={async (input) => {
          await boardMonitorsApi.save(
            input,
            editor === "new" ? undefined : editor.id,
          );
          refreshNotices();
          setEditor(undefined);
          if (scope && scope !== input.cardId) setScope(input.cardId);
          await run("refresh");
        }}
      />
    );

  return (
    <Modal
      open
      centered
      width={735}
      title={t(key + "title")}
      footer={null}
      onCancel={onClose}
    >
      <div className={styles.stack + " " + styles.body}>
        <div className={styles.toolbar}>
          <Segmented
            value={tab}
            onChange={setTab}
            options={[
              {
                value: "metrics",
                label: t(key + "metrics"),
                icon: <Activity size={14} />,
              },
              {
                value: "events",
                label: t(key + "events") + (unread ? ` (${unread})` : ""),
                icon: <BellRing size={14} />,
              },
            ]}
          />
          <div className={styles.row}>
            <Button
              aria-label={t("common.refresh")}
              icon={<RefreshCw size={14} />}
              disabled={!!busy}
              loading={busy === "refresh"}
              onClick={() => void run("refresh")}
            />
            {onChat && tab === "metrics" && sources.length > 0 && (
              <Button
                icon={<PromptIcon size={15} />}
                disabled={!!busy}
                onClick={() => onChat(scope)}
              >
                {t("boards.monitorChat.entry")}
              </Button>
            )}
            {tab === "metrics" && sources.length > 0 && (
              <Button
                type="primary"
                icon={<Plus size={15} />}
                disabled={!!busy}
                onClick={() => {
                  setError("");
                  setEditor("new");
                }}
              >
                {t(key + "new")}
              </Button>
            )}
          </div>
        </div>
        {sources.length > 0 && (
          <Select
            aria-label={t(key + "card")}
            value={scope}
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder={t(key + "all")}
            onChange={setScope}
            options={sources.map(({ id, label }) => ({
              value: id,
              label: board.name + " · " + label,
            }))}
          />
        )}
        {(error || failed) && (
          <Alert type="warning" message={error || t(key + "failed")} showIcon />
        )}
        <div className={styles.panel}>
          <div className={styles.toolbar}>
            <strong>{t(key + "quiet")}</strong>
            <div className={styles.row}>
              <Input
                type="time"
                aria-label={t(key + "quietStart")}
                value={quietStart}
                disabled={!!busy}
                onChange={(e) => setQuietStart(e.target.value)}
              />
              <Input
                type="time"
                aria-label={t(key + "quietEnd")}
                value={quietEnd}
                disabled={!!busy}
                onChange={(e) => setQuietEnd(e.target.value)}
              />
              <Button
                size="small"
                disabled={!!busy || !quietStart || !quietEnd}
                onClick={() =>
                  void run("quiet", () =>
                    boardMonitorsApi.saveSettings({
                      quietStart: quietStart.slice(0, 5),
                      quietEnd: quietEnd.slice(0, 5),
                    }),
                  )
                }
              >
                {t(key + "saveQuiet")}
              </Button>
              <Button
                size="small"
                disabled={!!busy}
                onClick={() =>
                  void run("quiet", async () => {
                    await boardMonitorsApi.saveSettings({
                      quietStart: null,
                      quietEnd: null,
                    });
                    setQuietStart("");
                    setQuietEnd("");
                  })
                }
              >
                {t(key + "clearQuiet")}
              </Button>
            </div>
          </div>
          <span className={styles.muted}>{t(key + "quietHint")}</span>
        </div>
        {tab === "metrics" ? (
          <>
            {shown.length > 0 && (
              <div className={styles.muted}>{t(key + "dedupe")}</div>
            )}
            {!failed && !shown.length && (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={t(
                  sources.length ? key + "empty" : "boards.smart.none",
                )}
              />
            )}
            {shown.map((monitor) => {
              const { id, enabled, checkedAt, filter, comparison } = monitor;
              return (
                <section key={id} className={styles.item}>
                  <div className={styles.toolbar}>
                    <div className={styles.row}>
                      <strong>{monitor.name}</strong>
                      <Status monitor={monitor} />
                    </div>
                    <Switch
                      size="small"
                      checked={enabled}
                      disabled={!!busy}
                      loading={busy === "toggle" + id}
                      aria-label={
                        t(enabled ? "common.disable" : "common.enable") +
                        " " +
                        monitor.name
                      }
                      onChange={(next) =>
                        void run("toggle" + id, () =>
                          boardMonitorsApi.toggle(id, next),
                        )
                      }
                    />
                  </div>
                  <span className={styles.muted}>
                    {monitor.boardName} · {monitor.cardTitle}
                  </span>
                  <div className={styles.row + " " + styles.value}>
                    <Value monitor={monitor} />
                  </div>
                  <div>
                    {formulaLabel(monitor, t)}
                    {filter && " · " + filter.field + " = " + filter.value}
                  </div>
                  {monitor.definition && (
                    <span className={styles.muted}>{monitor.definition}</span>
                  )}
                  <div className={styles.row}>
                    <span>
                      {t("boards.page.every", {
                        minutes: monitor.intervalMinutes,
                      })}
                    </span>
                    {comparison !== "none" && (
                      <span>
                        {t(key + comparison)} {monitor.threshold}
                        {monitor.unit} ·{" "}
                        {t(key + "times", { count: monitor.consecutive })}
                      </span>
                    )}
                  </div>
                  {monitor.error && (
                    <div className={styles.warning}>{monitor.error}</div>
                  )}
                  <div className={styles.toolbar}>
                    <span className={styles.muted}>
                      {checkedAt && (
                        <>
                          {t(key + "checked")}{" "}
                          <time dateTime={checkedAt}>
                            {formatServerIsoDateTime(checkedAt, timeZone)}
                          </time>
                        </>
                      )}
                    </span>
                    <div className={styles.row}>
                      <Button
                        size="small"
                        disabled={!!busy || !enabled}
                        loading={busy === "check" + id}
                        onClick={() =>
                          void run("check" + id, () =>
                            boardMonitorsApi.check(id),
                          )
                        }
                      >
                        {t(key + "check")}
                      </Button>
                      {onChat && (
                        <Button
                          size="small"
                          type="text"
                          icon={<SlidersHorizontal size={14} />}
                          disabled={!!busy}
                          onClick={() => onChat(monitor.cardId, monitor)}
                        >
                          {t("boards.monitorChat.edit")}
                        </Button>
                      )}
                      <Button
                        size="small"
                        type="text"
                        disabled={!!busy}
                        onClick={() => setEditor(monitor)}
                      >
                        {t("common.edit")}
                      </Button>
                      <Popconfirm
                        title={t(key + "remove")}
                        okText={t("common.delete")}
                        cancelText={t("common.cancel")}
                        okButtonProps={{ danger: true }}
                        onConfirm={() =>
                          run("remove" + id, () => boardMonitorsApi.remove(id))
                        }
                      >
                        <Button
                          size="small"
                          type="text"
                          danger
                          disabled={!!busy}
                        >
                          {t("common.delete")}
                        </Button>
                      </Popconfirm>
                    </div>
                  </div>
                </section>
              );
            })}
          </>
        ) : (
          <>
            {events.length > 0 && (
              <div className={styles.muted}>{t(key + "records")}</div>
            )}
            {!failed && !events.length && (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={t(key + "noEvents")}
              />
            )}
            {events.map(({ event, monitor }) => (
              <section className={styles.item} key={event.id}>
                <div className={styles.toolbar}>
                  <div className={styles.row}>
                    <Tag
                      color={event.kind === "recovery" ? "success" : "error"}
                    >
                      {t(
                        key +
                          (event.kind === "recovery"
                            ? "recovered"
                            : "triggered"),
                      )}
                    </Tag>
                    <strong>{monitor.name}</strong>
                  </div>
                  {event.read ? (
                    <span className={styles.muted}>{t(key + "seen")}</span>
                  ) : (
                    <Button
                      size="small"
                      disabled={!!busy}
                      onClick={() =>
                        void run("read" + monitor.id, () =>
                          boardMonitorsApi.read(monitor.id),
                        )
                      }
                    >
                      {t(key + "read")}
                    </Button>
                  )}
                </div>
                <div style={{ whiteSpace: "pre-line" }}>{event.message}</div>
                <div className={styles.muted}>
                  {t(key + "snapshot")} {snapshotText(event, monitor, "—")}
                  {event.threshold != null &&
                    ` · ${t(key + "threshold")} ${event.threshold}${
                      event.unit || monitor.unit
                    }`}
                  {" · "}
                  <time dateTime={event.at}>
                    {formatServerIsoDateTime(event.at, timeZone)}
                  </time>
                </div>
                <div className={styles.muted}>
                  {t(key + "currentValue")}{" "}
                  {monitor.value == null
                    ? "—"
                    : `${monitor.value}${monitor.unit}`}
                  {monitor.checkedAt && monitor.checkedAt !== event.at && (
                    <>
                      {" · "}
                      <time dateTime={monitor.checkedAt}>
                        {formatServerIsoDateTime(monitor.checkedAt, timeZone)}
                      </time>
                    </>
                  )}
                </div>
                <div className={styles.toolbar + " " + styles.muted}>
                  <span>
                    {monitor.boardName} · {monitor.cardTitle} ·{" "}
                    {t(key + event.channel)}
                  </span>
                </div>
                <div className={styles.row}>
                  <Button
                    size="small"
                    disabled={!!busy}
                    loading={busy === "ask" + event.id}
                    onClick={() => {
                      const table = sourceTable(monitor, board, datasets);
                      if (!table) {
                        setError(t(key + "askNeedData"));
                        return;
                      }
                      const prompt = t(key + "askPrompt", {
                        triggeredAt: formatServerIsoDateTime(
                          event.at,
                          timeZone,
                        ),
                        triggerValue: snapshotText(event, monitor, "—"),
                        threshold:
                          event.threshold == null
                            ? "—"
                            : `${event.threshold}${event.unit || monitor.unit}`,
                        checkedAt: monitor.checkedAt
                          ? formatServerIsoDateTime(monitor.checkedAt, timeZone)
                          : "—",
                        currentValue:
                          monitor.value == null
                            ? "—"
                            : `${monitor.value}${monitor.unit}`,
                      });
                      void run("ask" + event.id, async () => {
                        const result = await askBoard(
                          prompt,
                          [table],
                          new AbortController().signal,
                        );
                        setAnswers((previous) => ({
                          ...previous,
                          [event.id]: result,
                        }));
                      });
                    }}
                  >
                    {t(key + "ask")}
                  </Button>
                </div>
                {answers[event.id] && (
                  <div style={{ whiteSpace: "pre-line" }}>
                    {answers[event.id].answer}
                    {answers[event.id].warnings.map((note, index) => (
                      <div className={styles.muted} key={index}>
                        {note}
                      </div>
                    ))}
                  </div>
                )}
              </section>
            ))}
          </>
        )}
      </div>
    </Modal>
  );
}
