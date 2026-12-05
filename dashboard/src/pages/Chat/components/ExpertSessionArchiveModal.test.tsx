import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import ExpertSessionArchiveModal from "./ExpertSessionArchiveModal";
import { conversationsApi } from "../../../api/modules/conversations";
import { emitSessionEvent } from "../hooks/chatStore";

vi.mock("react-i18next", () => {
  const t = (key: string, values?: { count?: number }) =>
    values?.count === undefined ? key : `${key}:${values.count}`;
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../../api/modules/conversations", () => ({
  conversationsApi: { list: vi.fn(), archive: vi.fn() },
}));
vi.mock("../hooks/chatStore", () => ({ emitSessionEvent: vi.fn() }));
vi.mock("../../../utils/antdMessage", () => ({
  message: { success: vi.fn(), error: vi.fn() },
}));
vi.mock("../../../utils/apiError", () => ({
  apiErrorMessage: () => "archive failed",
}));

const row = (id: string) => ({
  thread_id: id,
  agent_id: "expert-a",
  agent_name: "Expert",
  title: id,
  kind: "expert",
  archived: false,
  last_active: 1,
  created_at: 1,
});
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(conversationsApi.list).mockResolvedValue({
    conversations: [row("one"), row("two")],
    has_more: true,
    next_offset: 50,
  });
  vi.mocked(conversationsApi.archive).mockImplementation(async (id) => row(id));
});

it("scopes search and paging to the expert and preserves selection across pages", async () => {
  render(
    <ExpertSessionArchiveModal agentId="expert-a" open onClose={() => {}} />,
  );
  await screen.findByText("one");
  expect(conversationsApi.list).toHaveBeenCalledWith({
    agent_id: "expert-a",
    archived: false,
    query: "",
    offset: 0,
  });
  fireEvent.click(screen.getAllByRole("checkbox")[1]);
  fireEvent.click(
    screen.getByRole("button", { name: "conversationLibrary.nextPage" }),
  );
  await waitFor(() =>
    expect(conversationsApi.list).toHaveBeenLastCalledWith({
      agent_id: "expert-a",
      archived: false,
      query: "",
      offset: 50,
    }),
  );
  expect(
    screen.getByRole("button", {
      name: "conversationLibrary.archiveSelected:1",
    }),
  ).toBeInTheDocument();
  fireEvent.change(
    screen.getByRole("searchbox", {
      name: "conversationLibrary.searchConversations",
    }),
    {
      target: { value: "project" },
    },
  );
  await waitFor(() =>
    expect(conversationsApi.list).toHaveBeenLastCalledWith({
      agent_id: "expert-a",
      archived: false,
      query: "project",
      offset: 0,
    }),
  );
});

it("archives only selected rows, refreshes successful conversations and retains failures for retry", async () => {
  vi.mocked(conversationsApi.archive).mockImplementation(async (id) => {
    if (id === "two") throw new Error("not available");
    return row(id);
  });
  render(
    <ExpertSessionArchiveModal agentId="expert-a" open onClose={() => {}} />,
  );
  await screen.findByText("one");
  fireEvent.click(screen.getAllByRole("checkbox")[0]);
  fireEvent.click(
    screen.getByRole("button", {
      name: "conversationLibrary.archiveSelected:2",
    }),
  );
  await screen.findByText("archive failed");
  expect(conversationsApi.archive).toHaveBeenCalledWith("one", true);
  expect(conversationsApi.archive).toHaveBeenCalledWith("two", true);
  expect(emitSessionEvent).toHaveBeenCalledExactlyOnceWith({
    kind: "sessionArchived",
    sessionId: "one",
    agentId: "expert-a",
  });
  expect(
    screen.getByRole("button", {
      name: "conversationLibrary.archiveSelected:1",
    }),
  ).toBeInTheDocument();
});
