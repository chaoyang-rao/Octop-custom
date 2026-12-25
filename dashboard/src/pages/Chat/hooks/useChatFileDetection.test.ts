import { describe, expect, it } from "vitest";
import { collectTurnToolMedia } from "../../../utils/collectTurnToolMedia";
import { splitAssistantTurn } from "../utils/messageContent";
import type { ChatMessage } from "./sseHelpers";
import {
  collectChatFilePaths,
  collectInlineOutputRefs,
} from "./useChatFileDetection";

function toolMsg(partial: {
  name: string;
  arguments: string;
  output?: string;
  content?: string;
}): ChatMessage {
  return {
    id: "t1",
    role: "assistant",
    content: partial.content ?? "",
    timestamp: 1,
    toolData: {
      name: partial.name,
      arguments: partial.arguments,
      output: partial.output,
    },
  };
}

describe("collectChatFilePaths", () => {
  it("counts one write per expert across workspace path aliases and ignores failed writes", () => {
    const write = {
      ...toolMsg({
        name: "write_file",
        arguments: JSON.stringify({ path: "./outbound/a.txt" }),
      }),
      speakerAgentId: "one",
    };
    const paths = collectChatFilePaths(
      [
        write,
        {
          ...write,
          editedFiles: [
            "/workspace/outbound/a.txt",
            "/home/u/.octop/agents/one/outbound/a.txt",
            "outbound/./a.txt",
          ],
        },
        { ...write, speakerAgentId: "two" },
        { ...write, status: "error", speakerAgentId: "three" },
      ],
      "host",
    );
    expect(paths).toHaveLength(2);
  });
  it("prefers a structured args path over result text", () => {
    const paths = collectChatFilePaths([
      toolMsg({
        name: "write_file",
        arguments: JSON.stringify({ path: "generated/report.pptx" }),
        output: "Wrote outbound/screenshots/harness.png",
        content: "Also mentioned outbound/screenshots/harness.png",
      }),
    ]);
    expect(paths).toEqual(["generated/report.pptx"]);
  });

  it("scans tool output when args have no path", () => {
    const paths = collectChatFilePaths([
      toolMsg({
        name: "write_file",
        arguments: JSON.stringify({ content: "hello" }),
        output: "Wrote /home/wally/.octop/agents/A1/outbound/notes.md",
      }),
    ]);
    expect(paths).toEqual(["/home/wally/.octop/agents/A1/outbound/notes.md"]);
  });
});

describe("inline expert deliverables", () => {
  it("keeps the producer and accepts workspace output links, without fetching external or failed artifacts", () => {
    const messages: ChatMessage[] = [
      {
        ...toolMsg({
          name: "write_file",
          arguments: JSON.stringify({ path: "generated/report.html" }),
          output: "Wrote file",
        }),
        speakerAgentId: "expert-a",
      },
      {
        id: "answer",
        role: "assistant",
        content:
          "[视频](<outbound/汇总 视频.mp4>) [外链](https://example.com/generated/a.html) [别的专家](/api/agents/expert-a/workspace/download?path=generated%2Fother.html) [上级](outbound/../other.html)",
        editedFiles: [
          "generated/report.html",
          "src/component.ts",
          "/tmp/private.html",
        ],
        speakerAgentId: "expert-b",
        timestamp: 2,
      },
      {
        ...toolMsg({
          name: "write_file",
          arguments: JSON.stringify({ path: "generated/failed.html" }),
          output: "Failed",
        }),
        status: "error",
      },
    ];

    expect(collectInlineOutputRefs(messages, "host")).toEqual([
      { agentId: "expert-a", path: "generated/report.html" },
      { agentId: "expert-b", path: "generated/report.html" },
      { agentId: "expert-b", path: "outbound/汇总 视频.mp4" },
    ]);
    expect(
      collectTurnToolMedia(splitAssistantTurn(messages), "host", messages)
        .files[2],
    ).toMatchObject({
      agentId: "expert-b",
      filename: "汇总 视频.mp4",
      inlineMedia: {
        kind: "video",
        url: "/api/agents/expert-b/media/preview?source=outbound%2F%E6%B1%87%E6%80%BB+%E8%A7%86%E9%A2%91.mp4",
      },
    });
  });

  it("does not show a second preview for a result already delivered as an attachment", () => {
    const sent = toolMsg({
      name: "send_file_to_user",
      arguments: JSON.stringify({ path: "outbound/report.html" }),
      output: JSON.stringify({
        type: "file",
        path: "outbound/report.html",
        filename: "report.html",
      }),
    });
    const messages: ChatMessage[] = [
      sent,
      {
        id: "answer",
        role: "assistant",
        timestamp: 2,
        content: "[报告](outbound/report.html)",
      },
    ];
    expect(
      collectTurnToolMedia(splitAssistantTurn(messages), "expert", messages)
        .files,
    ).toEqual([
      {
        url: "/api/agents/expert/workspace/download?path=outbound%2Freport.html",
        filename: "report.html",
        agentId: "expert",
      },
    ]);
  });
});
