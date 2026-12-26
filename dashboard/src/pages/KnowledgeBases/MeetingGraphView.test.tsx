import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import MeetingGraphView from "./MeetingGraphView";
import MeetingRemoteLibrary from "./MeetingRemoteLibrary";
import {
  meetingKnowledgeApi,
  type MeetingNoteGraph,
} from "../../api/modules/meetingKnowledge";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../api/modules/meetingKnowledge", () => ({
  meetingKnowledgeApi: {
    graph: vi.fn(),
    access: vi.fn(),
    library: vi.fn(),
    document: vi.fn(),
  },
}));
vi.mock("../../utils/apiError", () => ({
  apiErrorMessage: () => "权限已撤销",
}));
vi.mock("react-force-graph-2d", async () => {
  const React = await import("react");
  return {
    default: React.forwardRef(function ForceGraph(
      props: {
        graphData: { nodes: { id: string; kind: string; label: string }[] };
        onNodeClick: (node: unknown) => void;
        nodeLabel: string;
        linkLabel: string;
      },
      ref,
    ) {
      React.useImperativeHandle(ref, () => ({
        zoomToFit: vi.fn(),
        zoom: vi.fn(() => 1),
        centerAt: vi.fn(),
        d3Force: () => ({ strength: vi.fn(), distance: vi.fn() }),
        d3ReheatSimulation: vi.fn(),
      }));
      expect(props.nodeLabel).toBe("");
      expect(props.linkLabel).toBe("");
      return (
        <div>
          {props.graphData.nodes.map((node) => (
            <button key={node.id} onClick={() => props.onNodeClick(node)}>
              {node.label}
            </button>
          ))}
        </div>
      );
    }),
  };
});

const data: MeetingNoteGraph = {
  kb_id: "kb",
  name: "Department",
  revision: "one",
  note_count: 2,
  nodes: [
    {
      id: "note:a",
      kind: "note",
      label: "会议A",
      document_id: "a",
      path: "A.md",
    },
    {
      id: "note:b",
      kind: "note",
      label: "会议B",
      document_id: "b",
      path: "B.md",
    },
    { id: "tag:q", kind: "tag", label: "#质量", document_id: null, path: null },
  ],
  edges: [
    { source: "note:a", target: "note:b", kind: "meeting" },
    { source: "note:a", target: "tag:q", kind: "tag" },
  ],
};
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(meetingKnowledgeApi.graph).mockResolvedValue(structuredClone(data));
  vi.mocked(meetingKnowledgeApi.access).mockResolvedValue({
    enabled: true,
    name: "Department",
  });
  vi.mocked(meetingKnowledgeApi.library).mockResolvedValue({
    name: "Department",
    files: [{ id: "a", path: "A.md" }],
  });
  vi.mocked(meetingKnowledgeApi.document).mockResolvedValue({
    text: "会议A的原始内容",
  });
});

it("opens a note from the graph and can hide tag nodes", async () => {
  const open = vi.fn();
  render(<MeetingGraphView onOpenDocument={open} />);
  fireEvent.click(await screen.findByRole("button", { name: "会议A" }));
  expect(open).toHaveBeenCalledWith(data.nodes[0]);
  fireEvent.click(
    screen.getByRole("switch", { name: "meetingKnowledge.graph.tags" }),
  );
  expect(
    screen.queryByRole("button", { name: "#质量" }),
  ).not.toBeInTheDocument();
});
it("clears the previous graph when a new read is forbidden", async () => {
  render(<MeetingGraphView onOpenDocument={vi.fn()} />);
  await screen.findByRole("button", { name: "会议A" });
  vi.mocked(meetingKnowledgeApi.graph).mockRejectedValueOnce(
    new Error("forbidden"),
  );
  fireEvent.click(screen.getByRole("button", { name: "common.refresh" }));
  await screen.findByText("权限已撤销");
  expect(
    screen.queryByRole("button", { name: "会议A" }),
  ).not.toBeInTheDocument();
});
it("opens original content through the existing library reader", async () => {
  render(<MeetingRemoteLibrary />);
  fireEvent.click(await screen.findByRole("button", { name: /Department/ }));
  fireEvent.click(
    await screen.findByRole("tab", { name: "meetingKnowledge.graph.title" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "会议A" }));
  await screen.findByText("会议A的原始内容");
  expect(meetingKnowledgeApi.document).toHaveBeenCalledWith("a");
});
