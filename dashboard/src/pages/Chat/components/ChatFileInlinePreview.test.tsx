import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { requestBlob } from "../../../api/request";
import { ChatFilePreviewProvider } from "../ChatFilePreviewContext";
import type { ChatMessage } from "../hooks/useChat";
import AssistantTurnView from "./AssistantTurnView";
import ChatInputPreviewBar from "./ChatInputPreviewBar";
import { MessageFileCard } from "./MessageFileCard";

vi.mock("../../../api/request", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../api/request")>()),
  requestBlob: vi.fn(),
}));

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ activeAgentId: "host", agents: [] }),
}));

vi.mock("./MessageBubble", () => ({
  default: ({ message }: { message: ChatMessage }) => <p>{message.content}</p>,
}));

describe("chat attachment previews", () => {
  beforeEach(() => {
    vi.stubGlobal("IntersectionObserver", undefined);
    vi.mocked(requestBlob).mockReset();
  });

  afterEach(() => vi.unstubAllGlobals());

  it("renders a sandboxed HTML preview before sending, with the remove action", async () => {
    const html = "<h1>Attachment</h1>";
    const blob = Object.assign(new Blob([html]), { text: async () => html });
    vi.mocked(requestBlob).mockResolvedValue(blob);
    const onRemoveAttachment = vi.fn();
    render(
      <ChatInputPreviewBar
        agentId="test-agent"
        attachments={[
          {
            url: "/api/agents/test-agent/workspace/download?path=inbound%2Ftest.htm",
            filename: "test.htm",
            workspacePath: "inbound/test.htm",
            kind: "file",
          },
        ]}
        uploading={false}
        selectedConnectors={[]}
        selectedKnowledgeBaseIds={[]}
        onRemoveAttachment={onRemoveAttachment}
      />,
    );

    await waitFor(() => {
      const frame = document.querySelector('iframe[title="test.htm"]');
      expect(frame).toHaveAttribute("sandbox", "");
      expect(frame?.getAttribute("srcdoc")).toContain("default-src 'none'");
      expect(frame?.getAttribute("srcdoc")).toContain(html);
    });
    expect(requestBlob).toHaveBeenCalledWith(
      "/agents/test-agent/workspace/download?path=inbound%2Ftest.htm",
      { signal: expect.any(AbortSignal) },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "chat.removeAttachment" }),
    );
    expect(onRemoveAttachment).toHaveBeenCalledWith(0);
  });

  it("opens an expert's generated HTML directly in chat and keeps the sidebar action", async () => {
    const html = "<h1>Expert report</h1>";
    const reportPath =
      "/test/.octop/agents/report-expert/generated/report.html";
    vi.mocked(requestBlob).mockResolvedValue(
      Object.assign(new Blob([html]), { text: async () => html }),
    );
    const messages: ChatMessage[] = [
      {
        id: "sent",
        role: "tool",
        status: "done",
        content: "",
        timestamp: 1,
        speakerAgentId: "report-expert",
        toolData: {
          name: "send_file_to_user",
          arguments: JSON.stringify({ file_path: reportPath }),
          output: JSON.stringify({
            type: "file",
            path: reportPath,
            filename: "report.html",
          }),
        },
      },
      {
        id: "answer",
        role: "assistant",
        status: "done",
        timestamp: 2,
        speakerAgentId: "report-expert",
        content: "Report is ready.",
        editedFiles: [reportPath],
      },
    ];
    const openFilePreview = vi.fn();
    const view = (isTurnInProgress: boolean) => (
      <ChatFilePreviewProvider
        openFilePreview={openFilePreview}
        openKnowledgeCitation={vi.fn()}
      >
        <AssistantTurnView
          messages={messages}
          isTurnInProgress={isTurnInProgress}
        />
      </ChatFilePreviewProvider>
    );
    const { container, rerender } = render(view(true));
    await waitFor(() => expect(requestBlob).toHaveBeenCalledTimes(1));
    rerender(view(false));

    await waitFor(() => {
      const frame = container.querySelector('iframe[title="report.html"]');
      expect(frame).toHaveAttribute("sandbox", "");
      expect(frame?.getAttribute("srcdoc")).toContain(html);
    });
    expect(requestBlob).toHaveBeenCalledWith(
      "/agents/report-expert/workspace/download?path=generated%2Freport.html",
      { signal: expect.any(AbortSignal) },
    );
    expect(openFilePreview).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "chat.previewInSidebar" }),
    );
    expect(openFilePreview).toHaveBeenCalledWith(reportPath, "report-expert");
    expect(
      container.querySelector('iframe[title="report.html"]'),
    ).toBeInTheDocument();
  });

  it("does not automatically fetch host files, external links, or archives", () => {
    render(
      <>
        <MessageFileCard
          url=""
          agentId="test-agent"
          workspacePath="file:///fixtures/host.html"
          filename="host.html"
        />
        <MessageFileCard
          url="https://example.invalid/api/agents/test-agent/workspace/download?path=inbound%2Fexternal.html"
          agentId="test-agent"
          filename="external.html"
        />
        <MessageFileCard
          url="/api/agents/test-agent/workspace/download?path=inbound%2Farchive.zip"
          agentId="test-agent"
          filename="archive.zip"
        />
      </>,
    );

    expect(
      screen.getAllByRole("button", { name: "common.download" }),
    ).toHaveLength(3);
    expect(requestBlob).not.toHaveBeenCalled();
  });
});
