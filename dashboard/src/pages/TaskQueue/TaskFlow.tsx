import { useTranslation } from "react-i18next";
import { Check, ChevronRight, Clock, X } from "../../components/arcIcons";
import type { QueuedTask, TaskState } from "../../api/modules/tasks";
import { originReturned } from "./dispatchPresentation";
import styles from "./TaskFlow.module.less";

export const terminalTaskStates = new Set<TaskState>([
  "completed",
  "failed",
  "cancelled",
  "interrupted",
]);

function taskPhases(task: QueuedTask) {
  const executing = task.state === "running" || task.state === "waiting";
  const ended = terminalTaskStates.has(task.state);
  return [
    {
      key: "queued",
      state:
        task.state === "queued" || task.state === "paused"
          ? task.state
          : "completed",
    },
    {
      key: "execution",
      state: executing
        ? task.state
        : task.started_at != null
        ? "completed"
        : "pending",
    },
    {
      key: "result",
      state: ended ? task.state : "pending",
    },
  ] as const;
}

function handoffState(task: QueuedTask, origin: string | undefined) {
  if (
    !origin ||
    !task.dispatch?.origin_thread_id ||
    !terminalTaskStates.has(task.state)
  )
    return undefined;
  return originReturned(task.dispatch, task.attempt, task.state)
    ? "completed"
    : "pending";
}

export function StateMark({ state }: { state: string }) {
  const Icon =
    state === "completed"
      ? Check
      : state === "failed"
      ? X
      : state === "waiting"
      ? Clock
      : null;
  return (
    <span className={styles.stateMark} data-task-state={state} aria-hidden>
      {Icon && <Icon size={12} />}
    </span>
  );
}

export function TaskQueueTrack({
  task,
  origin,
}: {
  task: QueuedTask;
  origin?: string;
}) {
  const { t } = useTranslation();
  const handoff = handoffState(task, origin);
  if (task.state !== "running" && task.state !== "waiting" && !handoff)
    return null;

  const phases = taskPhases(task);
  const label = phases
    .map(
      ({ key, state }) =>
        `${t(`taskQueue.flow.${key}`)}: ${t(
          state === "pending"
            ? "taskQueue.flow.pending"
            : `taskQueue.states.${state}`,
        )}`,
    )
    .join(" · ");

  return (
    <div className={styles.queueTrack}>
      <div
        className={styles.trackBar}
        role="img"
        aria-label={label}
        title={label}
      >
        {phases.map(({ key, state }) => (
          <span key={key} data-task-state={state} aria-hidden />
        ))}
      </div>
      {handoff && (
        <span className={styles.trackHandoff} data-task-state={handoff}>
          <ChevronRight size={12} aria-hidden />
          {t(
            handoff === "completed"
              ? "taskQueue.flow.returnedTo"
              : "taskQueue.flow.awaitingReturnTo",
            { origin },
          )}
        </span>
      )}
    </div>
  );
}

const overviewStates = [
  { tone: "queued", states: ["queued", "paused"] },
  { tone: "running", states: ["running"] },
  { tone: "waiting", states: ["waiting"] },
] as const;

export function QueueActivity({ tasks }: { tasks: QueuedTask[] }) {
  const { t } = useTranslation();
  const counts = overviewStates.map(({ tone, states }) => ({
    tone,
    count: tasks.filter(({ state }) => states.some((item) => item === state))
      .length,
  }));
  if (!counts.some(({ count }) => count > 0)) return null;

  return (
    <dl
      className={styles.queueOverview}
      aria-label={t("taskQueue.flow.overview")}
    >
      {counts.map(({ tone, count }) => (
        <div className={styles.queueMetric} key={tone}>
          <dt>
            {count > 0 && <StateMark state={tone} />}
            {t(`taskQueue.flow.overviewStates.${tone}`)}
          </dt>
          <dd>{count}</dd>
        </div>
      ))}
    </dl>
  );
}

export function TaskLifecycle({
  task,
  expert,
  origin,
  formatTime,
}: {
  task: QueuedTask;
  expert: string;
  origin?: string;
  formatTime: (time: number) => string;
}) {
  const { t } = useTranslation();
  const details = {
    queued: formatTime(task.created_at),
    execution: expert,
    result: task.finished_at == null ? undefined : formatTime(task.finished_at),
  };
  const handoff = handoffState(task, origin);

  return (
    <section
      className={styles.lifecycle}
      aria-label={t("taskQueue.flow.progress")}
    >
      <h3>{t("taskQueue.flow.progress")}</h3>
      <ol className={styles.phases}>
        {taskPhases(task).map(({ key, state }) => (
          <li key={key} data-task-state={state}>
            <StateMark state={state} />
            <div>
              <strong>
                {key === "result" && terminalTaskStates.has(task.state)
                  ? t(`taskQueue.states.${task.state}`)
                  : t(`taskQueue.flow.${key}`)}
              </strong>
              {details[key] && <small>{details[key]}</small>}
            </div>
          </li>
        ))}
      </ol>
      {origin && (
        <div
          className={styles.returnLane}
          data-task-state={handoff ?? "pending"}
        >
          <span>{t("taskQueue.flow.handoff")}</span>
          <strong>{expert}</strong>
          <ChevronRight size={15} aria-hidden />
          <strong>{origin}</strong>
          <span>
            {t(
              handoff === "completed"
                ? "taskQueue.flow.returned"
                : "taskQueue.flow.awaitingReturn",
            )}
          </span>
        </div>
      )}
    </section>
  );
}
