import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import MeetingTodoReminders from "./MeetingTodoReminders";
import { meetingKnowledgeApi } from "../api/modules/meetingKnowledge";

const currentUser = { id: 3 };

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: { count?: number }) =>
      values?.count != null ? `${key}:${values.count}` : key,
  }),
}));
vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
}));
vi.mock("../hooks/useCurrentUser", () => ({
  useCurrentUser: () => currentUser,
}));
vi.mock("../api/modules/meetingKnowledge", () => ({
  meetingKnowledgeApi: {
    todoReminders: vi.fn(),
    ackTodoReminders: vi.fn(),
  },
}));

beforeEach(() => {
  vi.clearAllMocks();
  currentUser.id = 3;
});

it("shows in-app reminder counts without leaking titles", async () => {
  vi.mocked(meetingKnowledgeApi.todoReminders).mockResolvedValue({
    access: true,
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    items: [
      {
        id: "todo-1",
        title: "秘密行动项",
        owner: "Alice",
        due_date: "2026-12-25",
        status: "open",
        meeting_id: "123",
        source_doc_id: "",
        source_kind: "paste",
        excerpt: "内部决议",
        kind: "due",
        created_on: "2026-12-25",
      },
    ],
  });
  render(<MeetingTodoReminders />);
  expect(
    await screen.findByText("meetingKnowledge.reminderBody:1"),
  ).toBeInTheDocument();
  expect(screen.queryByText("秘密行动项")).not.toBeInTheDocument();
  expect(screen.queryByText("内部决议")).not.toBeInTheDocument();
});

it("clears reminders when the signed-in account changes", async () => {
  vi.mocked(meetingKnowledgeApi.todoReminders).mockResolvedValue({
    access: true,
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    items: [
      {
        id: "todo-1",
        title: "秘密行动项",
        owner: "Alice",
        due_date: "2026-12-24",
        status: "open",
        meeting_id: "123",
        source_doc_id: "",
        source_kind: "paste",
        excerpt: "",
        kind: "overdue",
        created_on: "2026-12-24",
      },
    ],
  });
  const view = render(<MeetingTodoReminders />);
  await screen.findByText("meetingKnowledge.reminderBody:1");
  currentUser.id = 9;
  vi.mocked(meetingKnowledgeApi.todoReminders).mockResolvedValue({
    access: false,
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    items: [],
  });
  view.rerender(<MeetingTodoReminders />);
  await waitFor(() =>
    expect(
      screen.queryByText("meetingKnowledge.reminderBody:1"),
    ).not.toBeInTheDocument(),
  );
});
