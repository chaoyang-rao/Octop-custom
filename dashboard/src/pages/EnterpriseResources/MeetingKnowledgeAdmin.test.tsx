import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import MeetingKnowledgeAdmin from "./MeetingKnowledgeAdmin";
import { meetingKnowledgeApi } from "../../api/modules/meetingKnowledge";
import { userGroupsApi } from "../../api/modules/userGroups";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 1 }),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../api/modules/meetingKnowledge", () => ({
  meetingKnowledgeApi: {
    admin: vi.fn(),
    save: vi.fn(),
    plugin: vi.fn(),
    issueToken: vi.fn(),
  },
}));
vi.mock("../../api/modules/knowledgeBases", () => ({
  knowledgeBasesApi: {
    list: vi.fn(async () => [
      { id: "kb", owner_user_id: 1, name: "Department" },
    ]),
  },
}));
vi.mock("../../api/modules/memberAccess", () => ({
  memberAccessApi: {
    read: vi.fn(async () => ({
      members: [
        {
          user_id: 2,
          display_name: "Alice",
          username: "alice",
          verified: true,
          disabled: false,
        },
      ],
    })),
  },
}));
vi.mock("../../api/modules/userGroups", () => ({
  userGroupsApi: { list: vi.fn() },
}));
vi.mock("../../utils/apiError", () => ({
  apiErrorMessage: () => "request failed",
}));

const state = {
  etag: "a".repeat(64),
  config: {
    enabled: true,
    name: "Department",
    kb_id: "kb",
    user_ids: [2],
    group_ids: [],
    owner_user_id: 1,
  },
  meetings: [
    {
      id: "meeting",
      meeting_id: "123",
      status: "ready",
      updated_at: 1796313600,
      sentence_count: 2,
      source_count: 1,
      error: null,
      summary_doc_id: "doc",
      transcript_doc_id: "raw",
    },
  ],
};
function renderAdmin() {
  return render(
    <MemoryRouter>
      <MeetingKnowledgeAdmin />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(meetingKnowledgeApi.admin).mockResolvedValue(state);
  vi.mocked(userGroupsApi.list).mockResolvedValue([]);
});

it("renders epoch seconds in the server timezone and saves selected scope with its original etag", async () => {
  vi.mocked(meetingKnowledgeApi.save).mockResolvedValue(state);
  renderAdmin();
  await screen.findByDisplayValue("Department");
  expect(
    screen.getByRole("link", { name: "meetingKnowledge.openLinkedBase" }),
  ).toHaveAttribute("href", "/enterprise/knowledge?kb=kb");
  expect(screen.getByText(/2026/)).toBeInTheDocument();
  expect(screen.queryByText(/58894/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("meetingKnowledge.name"), {
    target: { value: "Updated" },
  });
  fireEvent.click(screen.getByRole("button", { name: "common.save" }));
  await waitFor(() =>
    expect(meetingKnowledgeApi.save).toHaveBeenCalledWith(
      { ...state.config, name: "Updated" },
      state.etag,
    ),
  );
});

it("keeps saving disabled when department choices cannot load", async () => {
  vi.mocked(userGroupsApi.list).mockRejectedValue(new Error("unavailable"));
  renderAdmin();
  await screen.findByText("request failed");
  expect(screen.getByRole("button", { name: "common.save" })).toBeDisabled();
  expect(meetingKnowledgeApi.save).not.toHaveBeenCalled();
});
