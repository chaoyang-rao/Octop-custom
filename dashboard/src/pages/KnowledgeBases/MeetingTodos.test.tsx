import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import MeetingTodos from "./MeetingTodos";
import { meetingKnowledgeApi } from "../../api/modules/meetingKnowledge";

const currentUser = { id: 7 };

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => currentUser,
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../api/modules/meetingKnowledge", () => ({
  meetingKnowledgeApi: {
    access: vi.fn(),
    todos: vi.fn(),
    todoSummaries: vi.fn(),
    extractTodos: vi.fn(),
    confirmTodos: vi.fn(),
    patchTodo: vi.fn(),
  },
}));
vi.mock("../../utils/apiError", () => ({
  apiErrorMessage: () => "request failed",
}));

beforeEach(() => {
  vi.clearAllMocks();
  currentUser.id = 7;
  vi.mocked(meetingKnowledgeApi.access).mockResolvedValue({
    enabled: true,
    name: "部门会议",
  });
  vi.mocked(meetingKnowledgeApi.todos).mockResolvedValue({
    access: true,
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    items: [
      {
        id: "todo-1",
        title: "提交验收清单",
        owner: "Alice",
        due_date: "2026-12-25",
        status: "open",
        meeting_id: "123",
        source_doc_id: "sum-1",
        source_kind: "summary",
        excerpt: "",
        kind: "due",
        created_on: "2026-12-25",
      },
    ],
  });
  vi.mocked(meetingKnowledgeApi.todoSummaries).mockResolvedValue({
    name: "部门会议",
    files: [{ id: "sum-1", path: "123-会议纪要.md", meeting_id: "123" }],
  });
});

it("lets a regular member extract pasted minutes and confirm edited fields", async () => {
  vi.mocked(meetingKnowledgeApi.extractTodos).mockResolvedValue({
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    meeting_id: "paste",
    source_kind: "paste",
    source_doc_id: "",
    candidates: [
      {
        title: "粘贴事项",
        owner: "Alice",
        due_date: "2026-12-26",
        excerpt: "粘贴事项",
        duplicate: false,
        meeting_id: "paste",
      },
    ],
  });
  vi.mocked(meetingKnowledgeApi.confirmTodos).mockResolvedValue({
    items: [],
    skipped: 0,
  });
  render(<MeetingTodos />);
  fireEvent.click(
    await screen.findByRole("button", { name: "meetingKnowledge.todos" }),
  );
  await screen.findByText("提交验收清单");
  fireEvent.change(
    screen.getByPlaceholderText("meetingKnowledge.pastePlaceholder"),
    { target: { value: "- [ ] 粘贴事项" } },
  );
  fireEvent.click(
    screen.getByRole("button", { name: "meetingKnowledge.extractTodos" }),
  );
  const title = await screen.findByDisplayValue("粘贴事项");
  fireEvent.change(title, { target: { value: "确认后的标题" } });
  fireEvent.click(
    screen.getByRole("button", { name: "meetingKnowledge.confirmTodos" }),
  );
  await waitFor(() =>
    expect(meetingKnowledgeApi.confirmTodos).toHaveBeenCalledWith([
      {
        title: "确认后的标题",
        owner: "Alice",
        due_date: "2026-12-26",
        meeting_id: "paste",
        source_doc_id: "",
        excerpt: "粘贴事项",
      },
    ]),
  );
});

it("hides todo details after meeting access is revoked", async () => {
  vi.mocked(meetingKnowledgeApi.todos).mockResolvedValue({
    access: false,
    today: "2026-12-25",
    timezone: "Asia/Shanghai",
    items: [],
  });
  render(<MeetingTodos />);
  fireEvent.click(
    await screen.findByRole("button", { name: "meetingKnowledge.todos" }),
  );
  expect(
    await screen.findByText("meetingKnowledge.todosNoAccess"),
  ).toBeInTheDocument();
  expect(screen.queryByText("提交验收清单")).not.toBeInTheDocument();
});

it("postpones and completes a personal todo", async () => {
  vi.mocked(meetingKnowledgeApi.patchTodo).mockResolvedValue({
    id: "todo-1",
    title: "提交验收清单",
    owner: "Alice",
    due_date: "2026-12-26",
    status: "open",
    meeting_id: "123",
    source_doc_id: "sum-1",
    source_kind: "summary",
    excerpt: "",
    kind: "upcoming",
    created_on: "2026-12-25",
  });
  render(<MeetingTodos />);
  fireEvent.click(
    await screen.findByRole("button", { name: "meetingKnowledge.todos" }),
  );
  await screen.findByText("提交验收清单");
  fireEvent.click(
    screen.getByRole("button", { name: "meetingKnowledge.postpone" }),
  );
  await waitFor(() =>
    expect(meetingKnowledgeApi.patchTodo).toHaveBeenCalledWith("todo-1", {
      postpone_days: 1,
    }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "meetingKnowledge.completeTodo" }),
  );
  await waitFor(() =>
    expect(meetingKnowledgeApi.patchTodo).toHaveBeenCalledWith("todo-1", {
      status: "done",
    }),
  );
});
