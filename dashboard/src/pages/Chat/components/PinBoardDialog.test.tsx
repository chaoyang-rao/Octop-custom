import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { metricLabel, useBoards } from "../../Boards/model";
import MessageBubble from "./MessageBubble";

vi.mock("../../../i18n", () => ({
  default: { t: (key: string) => key },
}));

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 101, username: "ada" }),
}));

vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));

vi.mock("../../../context/VoiceOutputContext", () => ({
  useVoiceOutputContext: () => ({ speakingId: null }),
}));

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ agents: [] }),
}));

function readBoard() {
  const hook = renderHook(useBoards, { wrapper: App });
  const [state] = hook.result.current;
  hook.unmount();
  return state;
}

vi.mock("../hooks/chatStore", () => ({
  getSnapshot: () => ({
    messages: [
      { id: "u1", role: "user", content: "维修成功率？" },
      { id: "a1", role: "assistant", content: "周报" },
      { id: "u2", role: "user", content: "C 端质退率？" },
      { id: "a2", role: "assistant", content: "增加了 0.42 个百分点" },
      { id: "u3", role: "user", content: "负利润单量？" },
    ],
  }),
}));

function BoardDestination() {
  const { state } = useLocation();
  return <div>{state?.boardPrompt ?? "opened board"}</div>;
}

function showDialog(answer: string, messageId = "other") {
  render(
    <MemoryRouter initialEntries={["/chat/thread"]}>
      <App>
        <Routes>
          <Route
            path="/chat/:threadId"
            element={
              <MessageBubble
                message={{
                  id: messageId,
                  role: "assistant",
                  content: answer,
                  timestamp: Date.now(),
                  status: "done",
                }}
              />
            }
          />
          <Route path="/boards" element={<BoardDestination />} />
        </Routes>
      </App>
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByText("boardChat.pin"));
}

describe("Pinning assistant responses", () => {
  beforeEach(() => {
    const hook = renderHook(useBoards, { wrapper: App });
    act(() => {
      hook.result.current[1]({
        activeId: "mine",
        boards: [
          { id: "mine", name: "My board", cards: [], refreshMinutes: 30 },
        ],
      });
    });
    hook.unmount();
  });
  afterEach(() => localStorage.clear());

  it("carries only the current question into the MCP preview input without saving", () => {
    showDialog("private answer", "a2");
    fireEvent.click(screen.getByText("boardChat.custom"));
    expect(screen.getByText("C 端质退率？")).toBeVisible();
    expect(readBoard().boards[0].cards).toHaveLength(0);
  });

  it("suggests only the current turn and saves an editable live query without old values", () => {
    showDialog("增加了 0.42 个百分点，维修完成量为 1578", "a2");
    expect(screen.getByLabelText(metricLabel("c_rate"))).toBeChecked();
    expect(screen.getByLabelText(metricLabel("repair_count"))).toBeChecked();
    expect(screen.getByLabelText(metricLabel("repair_rate"))).not.toBeChecked();
    expect(
      screen.getByLabelText(metricLabel("negative_count")),
    ).not.toBeChecked();
    expect(readBoard().boards[0].cards).toHaveLength(0);
    fireEvent.click(screen.getByLabelText(metricLabel("repair_count")));
    fireEvent.click(screen.getByText("boardChat.open"));
    expect(screen.getByText("opened board")).toBeInTheDocument();
    const state = readBoard();
    expect(state.boards[0]).toMatchObject({
      id: "mine",
      refreshMinutes: 30,
      cards: [{ metrics: ["c_rate"], type: "kpi" }],
    });
    expect(JSON.stringify(state)).not.toContain("0.42");
    expect(JSON.stringify(state)).not.toContain("1578");
  });

  it("keeps unrecognized answers as explicit static notes and checks the new board name", async () => {
    showDialog("本周工作安排");
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByText("boardChat.new"));
    const saveBtn = screen.getByText("boardChat.save").closest("button");
    expect(saveBtn).toBeDisabled();
    const name = screen.getByLabelText("boardChat.name");
    fireEvent.change(name, { target: { value: "My board " } });
    expect(saveBtn).toBeDisabled();
    fireEvent.change(name, { target: { value: "Next week" } });
    fireEvent.change(screen.getByLabelText("boardChat.noteBody"), {
      target: { value: "周四开会" },
    });
    fireEvent.click(screen.getByText("boardChat.save"));
    const state = readBoard();
    expect(state.boards).toHaveLength(2);
    expect(state.boards[1]).toMatchObject({
      id: state.activeId,
      name: "Next week",
      cards: [{ type: "note", metrics: [], note: "周四开会" }],
    });
  });

  it("preserves the entire text and prevents silent truncation", () => {
    const answer = "长".repeat(4001);
    showDialog(answer);
    expect(screen.getByLabelText("boardChat.noteBody")).toHaveValue(answer);
    expect(screen.getByText("boardChat.open").closest("button")).toBeDisabled();
    expect(readBoard().boards[0].cards).toHaveLength(0);
  });
});
