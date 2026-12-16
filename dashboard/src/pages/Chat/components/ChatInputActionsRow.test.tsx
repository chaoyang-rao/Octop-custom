import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { ResolvedModel } from "../../../api/types";
import ChatInputActionsRow from "./ChatInputActionsRow";

// `isSttAvailable()` runs at module load, so the browser APIs it probes must
// exist before this module graph is imported.
vi.hoisted(() => {
  vi.stubGlobal("MediaRecorder", class {});
  Object.defineProperty(navigator, "mediaDevices", {
    value: { getUserMedia: () => Promise.resolve() },
    configurable: true,
  });
  return true;
});

vi.mock("./ContextWindowRing", () => ({
  default: () => null,
}));

const models: ResolvedModel[] = [
  {
    provider_id: 1,
    provider_name: "Provider",
    provider_kind: "openai",
    model: "compact-model",
    name: "Compact Model",
    context_window: 128_000,
  },
];

const baseProps = {
  isMobile: false,
  isStreaming: false,
  canSend: false,
  text: "",
  polishing: false,
  uploading: false,
  recording: false,
  transcribing: false,
  availableModels: models,
  onModelChange: vi.fn(),
  onConversationModeChange: vi.fn(),
  onHitlPolicyChange: vi.fn(),
  slashPickerGroups: null,
  slashMenuItems: [],
  onSlashShortcutSelect: vi.fn(),
  onFileSelect: vi.fn(),
  onFolderSelect: vi.fn(),
  onPolish: vi.fn(),
  onToggleVoice: vi.fn(),
  onCancel: vi.fn(),
  onSubmit: vi.fn(),
};

describe("ChatInputActionsRow plus menu", () => {
  it("opens the board editor from the plus menu only when offered", () => {
    const onEditBoard = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onEditBoard={onEditBoard} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(screen.getByText("boardChat.edit"));
    expect(onEditBoard).toHaveBeenCalledOnce();
  });

  it("sends the scoped company AUTO ref instead of falling back to a pinned expert model", async () => {
    const onModelChange = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          onModelChange={onModelChange}
          selectedModel="Provider/compact-model"
          defaultModel="Provider/compact-model"
          availableModels={[
            ...models,
            {
              provider_id: 2,
              provider_name: "词元内置-2",
              provider_kind: "enterprise",
              model: "auto",
              name: "AUTO",
              context_window: 1_000_000,
            },
          ]}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("composer-model-shortcut"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Auto", exact: true }),
    );
    expect(onModelChange).toHaveBeenCalledWith("词元内置-2/auto");
  });
  it.each([false, true])(
    "places the model selector innermost in the right actions on mobile=%s",
    (isMobile) => {
      render(
        <MemoryRouter>
          <ChatInputActionsRow {...baseProps} isMobile={isMobile} />
        </MemoryRouter>,
      );
      const actions = screen.getByTestId("composer-primary-actions");
      const slot = screen.getByTestId("composer-model-slot");
      expect(actions).toContainElement(
        screen.getByTestId("composer-model-shortcut"),
      );
      expect(slot.parentElement).toBe(actions);
      expect(actions.firstElementChild).toBe(slot);
      expect(actions.lastElementChild).toBe(
        screen.getByRole("button", { name: "Send", exact: true }),
      );
    },
  );

  it("keeps approval, shortcuts, and attachments on the toolbar", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("composer-plus")).toBeInTheDocument();
    expect(screen.getByTestId("hitl-policy-picker")).toBeInTheDocument();
    expect(screen.getByLabelText("快捷指令")).toBeInTheDocument();
    expect(screen.getByLabelText("Upload")).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Folder" })).toBeNull();
    expect(
      screen.queryByTestId("conversation-mode-picker"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("conversation-mode-hint"),
    ).not.toBeInTheDocument();
  });

  it("starts a folder upload from the toolbar", () => {
    const onFolderSelect = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onFolderSelect={onFolderSelect} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByLabelText("Upload"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Folder" }));
    expect(onFolderSelect).toHaveBeenCalledTimes(1);
  });

  it("starts a file upload from the same menu", () => {
    const onFileSelect = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onFileSelect={onFileSelect} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByLabelText("Upload"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Files" }));
    expect(onFileSelect).toHaveBeenCalledTimes(1);
  });

  it("shows a non-interactive Ask/Plan reminder in the toolbar gap", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} conversationMode="plan" />
      </MemoryRouter>,
    );

    const hint = screen.getByTestId("conversation-mode-hint");
    expect(hint).toHaveTextContent("chat.conversationMode.planReminder");
    expect(hint.parentElement?.className).not.toMatch(/actionsRowCompact/);
    expect(
      screen.queryByTestId("conversation-mode-picker"),
    ).not.toBeInTheDocument();
  });

  it("keeps the Ask/Plan reminder on mobile without a toolbar button", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} isMobile conversationMode="ask" />
      </MemoryRouter>,
    );

    const hint = screen.getByTestId("conversation-mode-hint");
    expect(hint).toHaveTextContent("chat.conversationMode.askReminder");
    expect(hint.parentElement?.className).toMatch(/actionsRowCompact/);
    expect(
      screen.queryByTestId("conversation-mode-picker"),
    ).not.toBeInTheDocument();
  });

  it("hides the approval picker when HITL policy cannot be changed", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onHitlPolicyChange={undefined} />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("hitl-policy-picker")).not.toBeInTheDocument();
    expect(screen.getByLabelText("快捷指令")).toBeInTheDocument();
  });

  it("opens the model picker from the persistent shortcut without a window drawer", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("composer-model-shortcut"));
    const panel = await screen.findByRole("dialog");
    expect(panel.querySelector("img")).not.toBeNull();
    expect(document.querySelector(".ant-drawer-content")).toBeNull();
    expect(document.querySelector(".ant-popover")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search models")).toBeInTheDocument();
  });

  it("filters models from the persistent picker search box", async () => {
    const extraModels: ResolvedModel[] = [
      ...models,
      {
        provider_id: 2,
        provider_name: "Other",
        provider_kind: "openai",
        model: "other-model",
        name: "Other Model",
        context_window: 128_000,
      },
    ];
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} availableModels={extraModels} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("composer-model-shortcut"));
    expect(
      await screen.findByText("Provider / Compact Model"),
    ).toBeInTheDocument();
    expect(screen.getByText("Other / Other Model")).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText("Search models"), {
      target: { value: "compact" },
    });
    expect(screen.getByText("Provider / Compact Model")).toBeInTheDocument();
    expect(screen.queryByText("Other / Other Model")).not.toBeInTheDocument();
  });

  it("shows a search box in the skill picker", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          availableSkills={[
            {
              slug: "demo",
              name: "Demo skill",
              description: "A demo skill",
              enabled: true,
              kind: "builtin",
            },
          ]}
          onInsertSkillCommand={vi.fn()}
        />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(await screen.findByText("chat.skillPicker"));
    expect(
      await screen.findByPlaceholderText("Search skills"),
    ).toBeInTheDocument();
  });
});

function renderRow(overrides: Record<string, unknown> = {}) {
  const handlers = {
    onVoiceStart: vi.fn(),
    onVoiceStop: vi.fn(),
    onToggleVoice: vi.fn(),
  };
  const view = render(
    <MemoryRouter>
      <ChatInputActionsRow
        isMobile={false}
        isStreaming={false}
        canSend={false}
        text=""
        polishing={false}
        uploading={false}
        recording={false}
        transcribing={false}
        slashPickerGroups={null}
        slashMenuItems={[]}
        onSlashShortcutSelect={vi.fn()}
        onFileSelect={vi.fn()}
        onPolish={vi.fn()}
        onCancel={vi.fn()}
        onSubmit={vi.fn()}
        {...handlers}
        {...overrides}
      />
    </MemoryRouter>,
  );
  const mic = view.getByRole("button", { name: "语音输入" });
  return { ...view, ...handlers, mic };
}

describe("ChatInputActionsRow voice button", () => {
  it("dictates while held down when realtime STT is on", () => {
    const { mic, onVoiceStart, onVoiceStop, onToggleVoice } = renderRow({
      voiceHoldToTalk: true,
    });

    fireEvent.pointerDown(mic);
    expect(onVoiceStart).toHaveBeenCalledTimes(1);

    fireEvent.pointerUp(mic);
    expect(onVoiceStop).toHaveBeenCalledTimes(1);

    // A plain click must not toggle the recorder in hold-to-talk mode.
    fireEvent.click(mic);
    expect(onToggleVoice).not.toHaveBeenCalled();
    expect(onVoiceStart).toHaveBeenCalledTimes(1);
  });

  it("finishes when the pointer slides off the button", () => {
    const { mic, onVoiceStop } = renderRow({ voiceHoldToTalk: true });

    fireEvent.pointerDown(mic);
    fireEvent.pointerLeave(mic);
    fireEvent.pointerUp(mic);

    expect(onVoiceStop).toHaveBeenCalledTimes(1);
  });

  it("keeps click-to-toggle when realtime STT is off", () => {
    const { mic, onToggleVoice, onVoiceStart } = renderRow();

    fireEvent.click(mic);
    expect(onToggleVoice).toHaveBeenCalledTimes(1);

    fireEvent.pointerDown(mic);
    expect(onVoiceStart).not.toHaveBeenCalled();
  });

  it("stays available while a reply is still streaming", () => {
    const { mic } = renderRow({ voiceHoldToTalk: true, isStreaming: true });

    expect(mic).not.toBeDisabled();
  });
});
