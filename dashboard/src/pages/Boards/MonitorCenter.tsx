import {
  Alert,
  Button,
  Empty,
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
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { boardMonitorsApi } from "../../api/modules/boardMonitors";
import type { BoardMonitor } from "../../api/types/boardMonitors";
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
                <div className={styles.toolbar + " " + styles.muted}>
                  <span>
                    {monitor.boardName} · {monitor.cardTitle} ·{" "}
                    {t(key + event.channel)}
                  </span>
                  <time dateTime={event.at}>
                    {formatServerIsoDateTime(event.at, timeZone)}
                  </time>
                </div>
              </section>
            ))}
          </>
        )}
      </div>
    </Modal>
  );
}
