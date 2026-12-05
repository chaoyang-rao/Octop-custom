import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { QueuedTask } from "../../api/modules/tasks";
import { QueueActivity, TaskLifecycle, TaskQueueTrack } from "./TaskFlow";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key} ${Object.values(values).join(" ")}` : key,
  }),
}));

function task(options: Partial<QueuedTask> = {}): QueuedTask {
  return {
    id: "task",
    task_id: "task",
    user_id: 1,
    agent_id: "expert",
    thread_id: null,
    title: "Report",
    state: "queued",
    run_id: null,
    step_key: null,
    dependencies: [],
    archived: false,
    attempt: 1,
    error_code: null,
    created_at: 10,
    updated_at: 10,
    started_at: null,
    finished_at: null,
    ...options,
  };
}

it("shows the live execution stage in the queue and omits a redundant finished track", () => {
  const { rerender } = render(
    <TaskQueueTrack task={task({ state: "running", started_at: 11 })} />,
  );
  const track = screen.getByRole("img");
  expect(track.querySelector('[data-task-state="running"]')).not.toBeNull();
  expect(track.querySelector('[data-task-state="pending"]')).not.toBeNull();

  rerender(
    <TaskQueueTrack task={task({ state: "completed", started_at: 11 })} />,
  );
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("updates both the row and detail only after the latest event reaches the origin", () => {
  const finished = task({
    state: "completed",
    started_at: 11,
    finished_at: 30,
    dispatch: {
      origin_thread_id: "source",
      coding_run: {},
      returned_attempt: 1,
      returned_state: "completed",
      current_event_id: 4,
      returned_event_id: 3,
    },
  });
  const layout = (row: QueuedTask) => (
    <>
      <TaskQueueTrack task={row} origin="Coordinator" />
      <TaskLifecycle
        task={row}
        expert="Analyst"
        origin="Coordinator"
        formatTime={String}
      />
    </>
  );
  const { rerender } = render(layout(finished));
  expect(
    screen.getByText("taskQueue.flow.awaitingReturnTo Coordinator"),
  ).toBeInTheDocument();
  expect(screen.getByText("taskQueue.flow.awaitingReturn")).toBeInTheDocument();

  rerender(
    layout({
      ...finished,
      dispatch: { ...finished.dispatch!, returned_event_id: 4 },
    }),
  );
  expect(
    screen.getByText("taskQueue.flow.returnedTo Coordinator"),
  ).toBeInTheDocument();
  expect(screen.getByText("taskQueue.flow.returned")).toBeInTheDocument();
});

it("hides the queue summary when there is no pending, running or waiting work", () => {
  const { rerender } = render(
    <QueueActivity tasks={[task({ state: "completed" })]} />,
  );
  expect(
    screen.queryByText("taskQueue.flow.overviewStates.waiting"),
  ).not.toBeInTheDocument();
  rerender(
    <QueueActivity
      tasks={[task({ state: "completed" }), task({ state: "waiting" })]}
    />,
  );
  expect(
    screen.getByText("taskQueue.flow.overviewStates.waiting"),
  ).toBeInTheDocument();
});
