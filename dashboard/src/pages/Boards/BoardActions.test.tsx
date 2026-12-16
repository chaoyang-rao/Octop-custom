import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, afterEach, it, expect, vi } from "vitest";
import { octopCronApi } from "../../api/modules/cronjob";
import type { OctopCronRow } from "../../api/types/cronjob";
import { readInputDraft, writeInputDraft } from "../Chat/hooks/chatStore";
import { LinkedAction } from "./BoardActions";
import type { SmartConfig } from "./types";
import SmartEditor from "./SmartEditor";

vi.mock("../../api/modules/cronjob", () => ({
  octopCronApi: { list: vi.fn(), get: vi.fn(), runNow: vi.fn() },
}));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ role: "admin", id: 1 }),
}));
vi.mock("../../context/AgentContext", () => ({
  useAgent: () => ({
    agents: [
      { name: "Local", agent_id: "local", state: "running", is_owner: true },
      {
        name: "Shadow",
        agent_id: "cloud",
        bridge: true,
        state: "running",
        is_owner: true,
      },
      { name: "Shared", agent_id: "shared", state: "running", is_owner: false },
    ],
  }),
}));
vi.mock("../Agent/Skills/useSkills", () => ({
  useSkills: () => ({
    skills: [
      { slug: "weekly", enabled: true },
      { slug: "blocked", enabled: false },
    ],
  }),
}));
vi.mock("../Agent/Skills/skillDisplayNames", () => ({
  useSkillDisplayName: () => (skill: { slug: string }) => skill.slug,
}));
vi.mock("../Chat/hooks/chatStore", () => ({
  readInputDraft: vi.fn(),
  writeInputDraft: vi.fn(),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("../../i18n", () => ({ default: { t: (s: string) => s } }));

const task: OctopCronRow = {
  id: "cron-1",
  name: "Weekly",
  agent_id: "local",
  session_key: "local:feishu:dept:group",
  prompt: "Send weekly report",
  enabled: true,
  trigger: "cron:1 2 * * *",
  task_type: "agent",
  fresh_thread: false,
  last_run_at: null,
  last_error: null,
  last_status: null,
  model: null,
};
const automation: SmartConfig = {
  agentId: "local",
  sourceIds: [],
  action: "automation",
  cronId: "cron-1",
  prompt: "",
};
const expert: SmartConfig = {
  agentId: "local",
  action: "expert",
  skill: "weekly",
  sourceIds: [],
  prompt: "Generate report",
};
function Location() {
  const { state, pathname } = useLocation();
  return (
    <span>
      {pathname} {state?.prefillInput}
    </span>
  );
}
function view(smart: SmartConfig) {
  return render(
    <MemoryRouter initialEntries={["/boards"]}>
      <App>
        <LinkedAction smart={smart} title="Go" />
        <Location />
      </App>
    </MemoryRouter>,
  );
}
beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  vi.mocked(readInputDraft).mockReturnValue("");
  vi.mocked(octopCronApi.get).mockResolvedValue(task);
  vi.mocked(octopCronApi.runNow).mockResolvedValue();
  return () => void styles.mockRestore();
});
afterEach(() => vi.clearAllMocks());

it("prefills a local expert and selected skill without sending", () => {
  view(expert);
  fireEvent.click(screen.getByText("Go"));
  expect(screen.getByText("/chat/local /weekly Generate report")).toBeVisible();
  expect(writeInputDraft).toHaveBeenCalledWith(
    "local",
    null,
    "/weekly Generate report",
  );
  expect(octopCronApi.runNow).not.toHaveBeenCalled();
});

it("keeps existing unsent text intact", async () => {
  vi.mocked(readInputDraft).mockReturnValue("private");
  view(expert);
  fireEvent.click(screen.getByText("Go"));
  await screen.findByText("boards.smart.draftHint");
  expect(screen.getByText("/boards")).toBeVisible();
  expect(writeInputDraft).not.toHaveBeenCalled();
});

it("saves only the selected enabled skill and prompt", async () => {
  const save = vi.fn();
  render(
    <MemoryRouter>
      <App>
        <SmartEditor
          kind="action"
          board={{ id: "a", name: "A", cards: [], refreshMinutes: 0 }}
          datasets={{}}
          onCancel={vi.fn()}
          onSave={save}
        />
      </App>
    </MemoryRouter>,
  );
  fireEvent.mouseDown(screen.getByLabelText("boards.smart.button"));
  fireEvent.click(await screen.findByText("boards.smart.expert"));
  fireEvent.mouseDown(screen.getByLabelText("boards.smart.agent"));
  expect(screen.queryByText("Shadow")).toBeNull();
  fireEvent.click(await screen.findByText("Local"));
  fireEvent.mouseDown(screen.getByLabelText("boards.smart.skill"));
  expect(screen.queryByText("blocked")).toBeNull();
  fireEvent.click(
    await screen.findByText("weekly", {
      selector: ".ant-select-item-option-content",
    }),
  );
  fireEvent.change(screen.getByLabelText("boards.smart.instructionText"), {
    target: { value: "Generate report" },
  });
  fireEvent.click(screen.getByText("boards.page.save"));
  expect(save.mock.calls[0][0].smart).toEqual(expert);
  expect(writeInputDraft).not.toHaveBeenCalled();
});

it("shows channel and task before explicitly confirming a mocked run", async () => {
  view(automation);
  fireEvent.click(screen.getByText("Go"));
  await screen.findByText("boards.smart.delivers");
  await waitFor(() => expect(screen.getByText(task.prompt)).toBeVisible());
  expect(screen.getByText(/local:feishu:dept/)).toBeVisible();
  expect(octopCronApi.runNow).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("boards.smart.confirmRun"));
  await waitFor(() =>
    expect(octopCronApi.runNow).toHaveBeenCalledWith("local", "cron-1"),
  );
  expect(octopCronApi.get).toHaveBeenCalledTimes(2);
});

it("requires new confirmation if the automation changed", async () => {
  vi.mocked(octopCronApi.get)
    .mockResolvedValueOnce(task)
    .mockResolvedValueOnce({ ...task, prompt: "Changed instruction" });
  view(automation);
  fireEvent.click(screen.getByText("Go"));
  fireEvent.click(await screen.findByText("boards.smart.confirmRun"));
  await screen.findByText("Changed instruction");
  expect(octopCronApi.runNow).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("common.cancel"));
  expect(octopCronApi.runNow).not.toHaveBeenCalled();
});

it.each(["shared", "cloud", "unknown"])(
  "blocks a task for an inaccessible expert %s",
  (agentId) => {
    view({ ...automation, agentId });
    expect(screen.getByText("boards.smart.actionUnavailable")).toBeVisible();
    expect(octopCronApi.get).not.toHaveBeenCalled();
  },
);
