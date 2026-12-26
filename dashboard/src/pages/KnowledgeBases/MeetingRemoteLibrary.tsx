import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Button,
  Empty,
  Modal,
  Space,
  Spin,
  Tabs,
  Typography,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  meetingKnowledgeApi,
  type MeetingLibrary,
} from "../../api/modules/meetingKnowledge";
import { apiErrorMessage } from "../../utils/apiError";
import MeetingGraphView from "./MeetingGraphView";

export default function MeetingRemoteLibrary() {
  const { t } = useTranslation();
  const [name, setName] = useState("");
  const [open, setOpen] = useState(false);
  const [view, setView] = useState("documents");
  const [library, setLibrary] = useState<MeetingLibrary>();
  const [document, setDocument] = useState<{ path: string; text: string }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(0);

  useEffect(() => {
    let mounted = true;
    void meetingKnowledgeApi
      .access()
      .then((access) => {
        if (mounted && access.enabled) setName(access.name);
      })
      .catch(() => undefined);
    return () => {
      mounted = false;
      pending.current++;
    };
  }, []);

  async function load<T>(read: () => Promise<T>, display: (value: T) => void) {
    const request = ++pending.current;
    setBusy(true);
    setError("");
    try {
      const result = await read();
      if (request === pending.current) display(result);
    } catch (cause) {
      if (request === pending.current) {
        setError(apiErrorMessage(cause, t("meetingKnowledge.failed"), t));
      }
    } finally {
      if (request === pending.current) setBusy(false);
    }
  }

  if (!name) return null;
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
          void load(meetingKnowledgeApi.library, setLibrary);
        }}
      >
        {name} · {t("meetingKnowledge.onlineLibrary")}
      </Button>
      <Modal
        open={open}
        title={library?.name || name}
        footer={null}
        width={view === "graph" ? 1180 : 840}
        onCancel={() => {
          pending.current++;
          setOpen(false);
          setBusy(false);
          setLibrary(undefined);
          setDocument(undefined);
          setError("");
          setView("documents");
        }}
      >
        <Tabs
          activeKey={view}
          onChange={setView}
          items={[
            { key: "documents", label: t("meetingKnowledge.graph.documents") },
            { key: "graph", label: t("meetingKnowledge.graph.title") },
          ]}
        />
        {view === "graph" ? (
          <MeetingGraphView
            onOpenDocument={(node) => {
              if (!node.document_id) return;
              setDocument(undefined);
              setView("documents");
              void load(
                () => meetingKnowledgeApi.document(node.document_id!),
                (value) =>
                  setDocument({
                    path: node.path || node.label,
                    text: value.text,
                  }),
              );
            }}
          />
        ) : (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            {error && <Alert message={error} type="error" />}
            {document ? (
              <>
                <Button
                  onClick={() => {
                    setDocument(undefined);
                    setError("");
                  }}
                >
                  {t("meetingKnowledge.backToLibrary")}
                </Button>
                <Typography.Title level={5}>{document.path}</Typography.Title>
                <Typography.Paragraph
                  style={{
                    whiteSpace: "pre-wrap",
                    overflowWrap: "anywhere",
                    maxHeight: "62vh",
                    overflow: "auto",
                  }}
                >
                  {document.text}
                </Typography.Paragraph>
              </>
            ) : (
              <>
                <Space wrap>
                  {library && (
                    <Typography.Text type="secondary">
                      {t("meetingKnowledge.libraryCount", {
                        count: library.files.length,
                      })}
                    </Typography.Text>
                  )}
                  <Button
                    loading={busy}
                    onClick={() =>
                      void load(meetingKnowledgeApi.library, setLibrary)
                    }
                  >
                    {t("common.refresh")}
                  </Button>
                </Space>
                <Spin spinning={busy}>
                  <Space direction="vertical" style={{ width: "100%" }}>
                    {library?.files.map((file) => (
                      <Button
                        key={file.id}
                        disabled={busy}
                        onClick={() =>
                          void load(
                            () => meetingKnowledgeApi.document(file.id),
                            (value) =>
                              setDocument({
                                path: file.path,
                                text: value.text,
                              }),
                          )
                        }
                        style={{
                          height: "auto",
                          whiteSpace: "normal",
                          textAlign: "left",
                        }}
                      >
                        {file.path}
                      </Button>
                    ))}
                    {library?.files.length === 0 && (
                      <Empty description={t("meetingKnowledge.libraryEmpty")} />
                    )}
                  </Space>
                </Spin>
              </>
            )}
          </Space>
        )}
      </Modal>
    </>
  );
}
