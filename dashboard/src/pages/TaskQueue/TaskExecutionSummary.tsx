import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { QueuedTask } from "../../api/modules/tasks";
import {
  loadTaskExecutionStats,
  type TaskExecutionStats,
} from "./executionStats";
import styles from "./TaskFlow.module.less";

export default function TaskExecutionSummary({ task }: { task: QueuedTask }) {
  const { t, i18n } = useTranslation();
  const {
    task_id: taskId,
    agent_id: agentId,
    thread_id: threadId,
    started_at: startedAt,
    finished_at: finishedAt,
  } = task;
  const [stats, setStats] = useState<TaskExecutionStats | null | undefined>();
  useEffect(() => {
    if (!threadId || startedAt == null || finishedAt == null) return;
    setStats(undefined);
    let live = true;
    void loadTaskExecutionStats({
      taskId,
      agentId,
      threadId,
      startedAt,
      finishedAt,
    })
      .then((result) => {
        if (live) setStats(result);
      })
      .catch(() => {
        if (live) setStats(null);
      });
    return () => {
      live = false;
    };
  }, [taskId, agentId, threadId, startedAt, finishedAt]);

  if (!threadId || startedAt == null || finishedAt == null) return null;
  const numberFormat = new Intl.NumberFormat(i18n.language);
  return (
    <section
      className={styles.executionSummary}
      aria-label={t("taskQueue.executionStats.title")}
    >
      <h3>{t("taskQueue.executionStats.title")}</h3>
      {!stats ? (
        <p>
          {t(
            stats === undefined
              ? "taskQueue.executionStats.loading"
              : "taskQueue.executionStats.unavailable",
          )}
        </p>
      ) : (
        <div className={styles.executionMetrics}>
          {stats.tools.length > 0 ? (
            <details>
              <summary>
                {t("taskQueue.executionStats.tools", {
                  count: stats.toolCount,
                })}
              </summary>
              <ul>
                {stats.tools.map(({ name, count }) => (
                  <li key={name}>
                    {name} × {numberFormat.format(count)}
                  </li>
                ))}
              </ul>
            </details>
          ) : (
            <span>
              {t("taskQueue.executionStats.tools", { count: stats.toolCount })}
            </span>
          )}
          {stats.cacheRead !== undefined && (
            <span>
              {t("taskQueue.executionStats.cache", {
                tokens: numberFormat.format(stats.cacheRead),
              })}
              {stats.cacheRatio !== undefined &&
                ` · ${Math.round(stats.cacheRatio * 100)}%`}
            </span>
          )}
          {stats.input !== undefined && (
            <span>
              {t("taskQueue.executionStats.input", {
                tokens: numberFormat.format(stats.input),
              })}
            </span>
          )}
          {stats.output !== undefined && (
            <span>
              {t("taskQueue.executionStats.output", {
                tokens: numberFormat.format(stats.output),
              })}
            </span>
          )}
        </div>
      )}
    </section>
  );
}
