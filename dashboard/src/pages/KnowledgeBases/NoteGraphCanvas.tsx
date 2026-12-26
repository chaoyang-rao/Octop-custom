import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Space, Typography, theme } from "antd";
import { useTranslation } from "react-i18next";
import ForceGraph2D, {
  type ForceGraphMethods,
  type NodeObject,
} from "react-force-graph-2d";
import {
  type MeetingNoteGraph,
  type MeetingNoteNode,
  type MeetingNoteEdge,
} from "../../api/modules/meetingKnowledge";
import styles from "./MeetingGraphView.module.less";

type CanvasNode = NodeObject<MeetingNoteNode>;
type CanvasLink = Pick<MeetingNoteEdge, "kind">;

export default function NoteGraphCanvas({
  graph,
  showTags,
  focusId,
  onSelect,
  onOpenDocument,
}: {
  graph: MeetingNoteGraph;
  showTags: boolean;
  focusId: string;
  onSelect: (id: string) => void;
  onOpenDocument: (node: MeetingNoteNode) => void;
}) {
  const { t } = useTranslation();
  const { token } = theme.useToken();
  const container = useRef<HTMLDivElement>(null);
  const engine = useRef<ForceGraphMethods<MeetingNoteNode, CanvasLink>>();
  const pool = useRef(new Map<string, CanvasNode>());
  const fitted = useRef(false);
  const [width, setWidth] = useState(800);
  const [hover, setHover] = useState("");
  const data = useMemo(() => {
    const next = new Map<string, CanvasNode>();
    for (const node of graph.nodes)
      next.set(node.id, { ...pool.current.get(node.id), ...node });
    pool.current = next;
    const nodes = [...next.values()].filter(
      (node) => showTags || node.kind !== "tag",
    );
    const ids = new Set(nodes.map((node) => node.id));
    return {
      nodes,
      links: graph.edges
        .filter((edge) => ids.has(edge.source) && ids.has(edge.target))
        .map((edge) => ({ ...edge })),
    };
  }, [graph, showTags]);
  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const measure = () =>
      setWidth(Math.max(200, Math.floor(element.clientWidth)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const fit = useCallback(() => {
    const api = engine.current;
    if (!api) return;
    api.zoomToFit(0, Math.min(110, width / 4));
    if (api.zoom() > 2) api.zoom(2, 0);
  }, [width]);
  useEffect(() => {
    fitted.current = false;
    const api = engine.current;
    api?.d3Force("charge")?.strength(-180);
    api?.d3Force("link")?.distance(95);
    api?.d3ReheatSimulation();
  }, [data]);
  useEffect(() => {
    const node = pool.current.get(focusId);
    if (node?.x !== undefined && node.y !== undefined)
      engine.current?.centerAt(node.x, node.y, 0);
  }, [focusId]);
  const highlighted = hover || focusId;
  const neighbors = useMemo(() => {
    const ids = new Set([highlighted]);
    for (const edge of graph.edges) {
      if (edge.source === highlighted) ids.add(edge.target);
      if (edge.target === highlighted) ids.add(edge.source);
    }
    return ids;
  }, [graph, highlighted]);
  const active = graph.nodes.find((node) => node.id === highlighted);

  return (
    <div ref={container} className={styles.canvasWrap}>
      <Space wrap style={{ marginBottom: 8 }}>
        <Button onClick={fit}>{t("meetingKnowledge.graph.fit")}</Button>
        <Button
          aria-label={t("meetingKnowledge.graph.zoomOut")}
          onClick={() =>
            engine.current?.zoom((engine.current.zoom() || 1) / 1.3, 0)
          }
        >
          −
        </Button>
        <Button
          aria-label={t("meetingKnowledge.graph.zoomIn")}
          onClick={() =>
            engine.current?.zoom((engine.current.zoom() || 1) * 1.3, 0)
          }
        >
          +
        </Button>
        <Typography.Text type="secondary">
          {t("meetingKnowledge.graph.gestures")}
        </Typography.Text>
      </Space>
      <div
        className={styles.canvas}
        role="img"
        aria-label={t("meetingKnowledge.graph.canvas")}
        style={{
          background: token.colorBgLayout,
          borderColor: token.colorBorderSecondary,
        }}
      >
        <ForceGraph2D<MeetingNoteNode, CanvasLink>
          ref={engine}
          width={width}
          height={560}
          graphData={data}
          backgroundColor={token.colorBgLayout}
          nodeRelSize={3}
          nodeVal={(node) => (node.kind === "note" ? 2 : 1)}
          nodeLabel=""
          linkLabel=""
          nodeColor={(node) =>
            highlighted && neighbors.has(node.id)
              ? token.colorPrimary
              : node.kind === "tag"
              ? token.colorWarning
              : token.colorTextTertiary
          }
          linkColor={(link) => {
            const source =
              typeof link.source === "object" ? link.source.id : link.source;
            const target =
              typeof link.target === "object" ? link.target.id : link.target;
            return highlighted &&
              (source === highlighted || target === highlighted)
              ? token.colorPrimaryBorder
              : token.colorBorder;
          }}
          linkWidth={1}
          cooldownTicks={120}
          enableNodeDrag
          enableZoomInteraction
          enablePanInteraction
          nodeCanvasObjectMode={() => "after"}
          nodeCanvasObject={(node, context, scale) => {
            if (graph.nodes.length > 40 && !neighbors.has(node.id) && scale < 2)
              return;
            const text = Array.from(node.label);
            const label =
              text.length > 17 ? text.slice(0, 16).join("") + "…" : node.label;
            context.font = `${12 / scale}px sans-serif`;
            context.textAlign = "center";
            context.textBaseline = "top";
            context.fillStyle = token.colorText;
            context.fillText(label, node.x || 0, (node.y || 0) + 7 / scale);
          }}
          onNodeHover={(node) => setHover(node?.id || "")}
          onNodeClick={(node) => {
            onSelect(node.id);
            if (node.kind === "note" && node.document_id) onOpenDocument(node);
          }}
          onEngineStop={() => {
            if (!fitted.current) {
              fitted.current = true;
              fit();
            }
          }}
        />
      </div>
      <Typography.Paragraph
        type="secondary"
        style={{ minHeight: 24, margin: "8px 0 0", overflowWrap: "anywhere" }}
      >
        {active
          ? `${active.label}${
              active.kind === "unresolved"
                ? ` — ${t("meetingKnowledge.graph.unresolved")}`
                : ""
            }`
          : t("meetingKnowledge.graph.legend")}
      </Typography.Paragraph>
    </div>
  );
}
