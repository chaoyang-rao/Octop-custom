import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  Alert,
  Button,
  Empty,
  Select,
  Space,
  Spin,
  Switch,
  Typography,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  meetingKnowledgeApi,
  type MeetingNoteGraph,
  type MeetingNoteNode,
} from "../../api/modules/meetingKnowledge";
import { apiErrorMessage } from "../../utils/apiError";
import styles from "./MeetingGraphView.module.less";

const NoteGraphCanvas = lazy(() => import("./NoteGraphCanvas"));

export default function MeetingGraphView({
  onOpenDocument,
}: {
  onOpenDocument: (node: MeetingNoteNode) => void;
}) {
  const { t } = useTranslation();
  const [graph, setGraph] = useState<MeetingNoteGraph>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [showTags, setShowTags] = useState(true);
  const [selected, setSelected] = useState("");
  const sequence = useRef(0);
  const load = useCallback(
    async (manual = true) => {
      const request = ++sequence.current;
      if (manual) setBusy(true);
      try {
        const next = await meetingKnowledgeApi.graph();
        if (request !== sequence.current) return;
        setGraph((previous) =>
          previous?.revision === next.revision ? previous : next,
        );
        setSelected((previous) =>
          next.nodes.some((node) => node.id === previous) ? previous : "",
        );
        setError("");
      } catch (cause) {
        if (request === sequence.current) {
          setGraph(undefined);
          setSelected("");
          setError(
            apiErrorMessage(cause, t("meetingKnowledge.graph.failed"), t),
          );
        }
      } finally {
        if (request === sequence.current) setBusy(false);
      }
    },
    [t],
  );
  const cancel = useCallback(() => {
    sequence.current++;
  }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => {
      if (!document.hidden) void load(false);
    }, 30000);
    return () => {
      window.clearInterval(timer);
      cancel();
    };
  }, [cancel, load]);
  const active = graph?.nodes.find((node) => node.id === selected);

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Typography.Text type="secondary">
        {t("meetingKnowledge.graph.intro")}
      </Typography.Text>
      {error && <Alert type="error" showIcon message={error} />}
      <div className={styles.toolbar}>
        <Select
          className={styles.search}
          showSearch
          allowClear
          optionFilterProp="label"
          aria-label={t("meetingKnowledge.graph.search")}
          placeholder={t("meetingKnowledge.graph.search")}
          value={selected || undefined}
          options={graph?.nodes.map((node) => ({
            value: node.id,
            label: node.label,
          }))}
          onChange={(value) => setSelected(value || "")}
        />
        <Space>
          <Switch
            checked={showTags}
            onChange={setShowTags}
            aria-label={t("meetingKnowledge.graph.tags")}
          />
          {t("meetingKnowledge.graph.tags")}
        </Space>
        <Button loading={busy} onClick={() => void load()}>
          {t("common.refresh")}
        </Button>
        <Button
          disabled={active?.kind !== "note"}
          onClick={() => active && onOpenDocument(active)}
        >
          {t("meetingKnowledge.graph.open")}
        </Button>
      </div>
      <Spin spinning={busy}>
        {graph?.note_count ? (
          <Suspense fallback={<Spin />}>
            <NoteGraphCanvas
              graph={graph}
              showTags={showTags}
              focusId={selected}
              onSelect={setSelected}
              onOpenDocument={onOpenDocument}
            />
          </Suspense>
        ) : (
          <Empty description={t("meetingKnowledge.graph.empty")} />
        )}
      </Spin>
      {graph && (
        <Typography.Text type="secondary">
          {t("meetingKnowledge.graph.count", {
            notes: graph.note_count,
            nodes: graph.nodes.length,
            edges: graph.edges.length,
          })}
        </Typography.Text>
      )}
    </Space>
  );
}
