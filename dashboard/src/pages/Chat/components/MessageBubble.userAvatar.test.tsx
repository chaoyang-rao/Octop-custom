import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";
import type { ChatMessage } from "../hooks/useChat";
import type { OctopUser } from "../../../api/modules/auth";
import type { OctopAgent } from "../../../context/AgentContext";

const currentUser: Partial<OctopUser> = {
  username: "ada",
  display_name: "Ada",
  avatar_icon: "business",
  avatar_url: null,
};

const agentContext: {
  activeAgent: Partial<OctopAgent>;
  agents: Partial<OctopAgent>[];
} = {
  activeAgent: { agent_id: "host", name: "助手", icon_name: "bot" },
  agents: [],
};

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
}));

vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => currentUser,
}));

vi.mock("../../../hooks/useAuthImageSrc", () => ({
  useAuthImageSrc: (url: string) => ({
    src: url || "",
    loadState: url ? "ready" : "idle",
  }),
}));

vi.mock("../../../context/VoiceOutputContext", () => ({
  useVoiceOutputContext: () => ({ speakingId: null, speak: vi.fn() }),
}));

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => agentContext,
}));

function userMessage(extra: Partial<ChatMessage> = {}): ChatMessage {
  return {
    id: extra.id ?? "u1",
    role: "user",
    content: extra.content ?? "hello there",
    status: "done",
    timestamp: Date.now(),
    ...extra,
  };
}

describe("MessageBubble user avatar", () => {
  it("shows the account preset icon instead of name initials", () => {
    currentUser.avatar_icon = "doctor";
    currentUser.avatar_url = null;
    render(<MessageBubble message={userMessage()} showAvatar />);

    const sender = screen.getByLabelText("Ada");
    expect(sender.querySelector("img")).toBeTruthy();
    expect(sender.querySelector("svg")).toBeNull();
    expect(sender).not.toHaveTextContent("A");
  });

  it("keeps the account name initials when no account icon is chosen", () => {
    currentUser.avatar_icon = null;
    currentUser.avatar_url = null;
    render(<MessageBubble message={userMessage()} showAvatar />);

    const sender = screen.getByText("AD");
    expect(sender).toHaveAttribute("aria-label", "Ada");
    expect(sender).toHaveTextContent("AD");
    expect(sender.querySelector("svg")).toBeNull();
    expect(sender.querySelector("img")).toBeNull();
  });

  it("shows the uploaded account photo when present", () => {
    currentUser.avatar_icon = "user";
    currentUser.avatar_url = "/api/users/7/avatar";
    render(<MessageBubble message={userMessage()} showAvatar />);

    const sender = screen.getByLabelText("Ada");
    expect(sender.querySelector("img")).toHaveAttribute(
      "src",
      "/api/users/7/avatar",
    );
    expect(sender.querySelector("svg")).toBeNull();
  });
});

describe("MessageBubble user message links", () => {
  it("links pasted web addresses while preserving the original message text", () => {
    const doc = "https://example.com/wiki/doc?view=full&lang=zh#title";
    const reference = "http://example.com/Topic_(example)";
    const content = `飞书文档 ${doc}。\n参考（${reference}），保持原样。 javascript:alert(1) https://.`;
    const { container } = render(
      <MessageBubble message={userMessage({ content })} />,
    );

    const link = screen.getByRole("link", { name: doc });
    expect(link).toHaveAttribute("href", doc);
    expect(link).toHaveAttribute("target", "_blank");
    expect(screen.getByRole("link", { name: reference })).toHaveAttribute(
      "href",
      reference,
    );
    expect(screen.getAllByRole("link")).toHaveLength(2);
    expect(container.textContent).toContain(content);
  });
});

describe("MessageBubble expert color", () => {
  it("uses the conversation expert's rendered avatar color during a route change", () => {
    agentContext.activeAgent = {
      agent_id: "previous",
      avatar_shape: "blob",
      avatar_color: "red",
    };
    agentContext.agents = [
      { agent_id: "blue", icon_url: "/expert-avatars/v3/star-blue.svg" },
      {
        agent_id: "cyan",
        config: { avatar: { shape: "blob", color: "jade" } },
      },
    ];
    const msg = userMessage();
    const { rerender } = render(<MessageBubble message={msg} agentId="blue" />);
    const bubble = screen.getByText("hello there").parentElement;
    expect(bubble).toHaveAttribute("data-expert-color", "blue");
    expect(bubble?.style.getPropertyValue("--chat-expert-bubble-color")).toBe(
      "#1084FE",
    );

    rerender(<MessageBubble message={msg} agentId="cyan" />);
    expect(screen.getByText("hello there").parentElement).toHaveAttribute(
      "data-expert-color",
      "cyan",
    );
  });

  it("uses the primary expert's theme color and keeps a team bubble neutral", () => {
    agentContext.activeAgent = {
      agent_id: "host",
      avatar_shape: "star",
      avatar_color: "violet",
      is_team_primary: true,
    };
    agentContext.agents = [
      {
        agent_id: "team",
        kind: "team",
        avatar_shape: "star",
        avatar_color: "violet",
      },
    ];
    const msg = userMessage();
    const { rerender } = render(<MessageBubble message={msg} agentId="host" />);
    const bubble = screen.getByText("hello there").parentElement;
    expect(bubble).toHaveAttribute("data-expert-color", "primary");
    expect(bubble?.style.getPropertyValue("--chat-expert-bubble-color")).toBe(
      "var(--octop-primary-body)",
    );

    rerender(<MessageBubble message={msg} agentId="team" />);
    expect(screen.getByText("hello there").parentElement).not.toHaveAttribute(
      "data-expert-color",
    );
  });
});
