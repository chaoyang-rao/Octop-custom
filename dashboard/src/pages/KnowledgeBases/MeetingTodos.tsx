import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Button,
  Empty,
  Input,
  Modal,
  Select,
  Space,
  Tag,
  Typography,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  meetingKnowledgeApi,
  type MeetingTodo,
  type MeetingTodoCandidate,
} from "../../api/modules/meetingKnowledge";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { apiErrorMessage } from "../../utils/apiError";

type Draft = MeetingTodoCandidate & { selected: boolean };

function kindLabel(item: MeetingTodo, t: (key: string) => string): string {
  if (item.status === "done") return t("meetingKnowledge.todoDone");
  if (item.kind === "overdue") return t("meetingKnowledge.todoOverdue");
  if (item.kind === "due") return t("meetingKnowledge.todoDueToday");
  if (item.kind === "upcoming") return t("meetingKnowledge.todoUpcoming");
  return t("meetingKnowledge.todoOpen");
}

export default function MeetingTodos() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const timezone = useServerTimezone();
  const userId = user?.id ?? null;
  const [enabled, setEnabled] = useState(false);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [access, setAccess] = useState(true);
  const [today, setToday] = useState("");
  const [items, setItems] = useState<MeetingTodo[]>([]);
  const [summaries, setSummaries] = useState<
    { id: string; path: string; meeting_id: string }[]
  >([]);
  const [documentId, setDocumentId] = useState<string>();
  const [paste, setPaste] = useState("");
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [sourceDocId, setSourceDocId] = useState("");
  const pending = useRef(0);

  const resetLocal = () => {
    pending.current++;
    setOpen(false);
    setBusy(false);
    setError("");
    setNotice("");
    setAccess(true);
    setToday("");
    setItems([]);
    setSummaries([]);
    setDocumentId(undefined);
    setPaste("");
    setDrafts([]);
    setSourceDocId("");
  };

  useEffect(() => {
    resetLocal();
    setEnabled(false);
    if (userId == null) return;
    let mounted = true;
    void meetingKnowledgeApi
      .access()
      .then((value) => {
        if (mounted && value.enabled) setEnabled(true);
      })
      .catch(() => undefined);
    return () => {
      mounted = false;
    };
  }, [userId]);

  async function loadBoard() {
    const request = ++pending.current;
    setBusy(true);
    setError("");
    try {
      const [board, readable] = await Promise.all([
        meetingKnowledgeApi.todos(),
        meetingKnowledgeApi.todoSummaries().catch(() => ({ files: [] })),
      ]);
      if (request !== pending.current) return;
      setAccess(board.access);
      setToday(board.today);
      setItems(board.access ? board.items : []);
      setSummaries(board.access ? readable.files : []);
      if (!board.access) {
        setDrafts([]);
        setPaste("");
      }
    } catch (cause) {
      if (request === pending.current) {
        setError(apiErrorMessage(cause, t("meetingKnowledge.failed"), t));
        setItems([]);
        setDrafts([]);
      }
    } finally {
      if (request === pending.current) setBusy(false);
    }
  }

  const selectedDrafts = useMemo(
    () =>
      drafts.filter(
        (item) => item.selected && item.title.trim() && item.due_date,
      ),
    [drafts],
  );

  if (!enabled) return null;
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
          void loadBoard();
        }}
      >
        {t("meetingKnowledge.todos")}
      </Button>
      <Modal
        open={open}
        title={t("meetingKnowledge.todos")}
        footer={null}
        width={840}
        onCancel={resetLocal}
      >
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Typography.Paragraph type="secondary">
            {t("meetingKnowledge.todosHint")} {timezone}
            {today ? ` · ${today}` : ""}
          </Typography.Paragraph>
          {error && <Alert type="error" message={error} />}
          {notice && <Alert type="info" message={notice} />}
          {!access ? (
            <Alert
              type="warning"
              message={t("meetingKnowledge.todosNoAccess")}
            />
          ) : (
            <>
              <Space wrap>
                <Select
                  allowClear
                  placeholder={t("meetingKnowledge.selectSummary")}
                  style={{ minWidth: 260 }}
                  value={documentId}
                  options={summaries.map((file) => ({
                    value: file.id,
                    label: file.path,
                  }))}
                  onChange={(value) => setDocumentId(value)}
                />
                <Button
                  loading={busy}
                  disabled={!documentId}
                  onClick={() =>
                    void (async () => {
                      setBusy(true);
                      setError("");
                      try {
                        const extracted =
                          await meetingKnowledgeApi.extractTodos({
                            document_id: documentId,
                          });
                        setSourceDocId(extracted.source_doc_id);
                        setDrafts(
                          extracted.candidates.map((item) => ({
                            ...item,
                            selected: !item.duplicate,
                          })),
                        );
                      } catch (cause) {
                        setError(
                          apiErrorMessage(
                            cause,
                            t("meetingKnowledge.failed"),
                            t,
                          ),
                        );
                      } finally {
                        setBusy(false);
                      }
                    })()
                  }
                >
                  {t("meetingKnowledge.extractSummary")}
                </Button>
              </Space>
              <Input.TextArea
                rows={4}
                value={paste}
                placeholder={t("meetingKnowledge.pastePlaceholder")}
                onChange={(event) => setPaste(event.target.value)}
              />
              <Button
                loading={busy}
                disabled={!paste.trim()}
                onClick={() =>
                  void (async () => {
                    setBusy(true);
                    setError("");
                    try {
                      const extracted = await meetingKnowledgeApi.extractTodos({
                        text: paste,
                      });
                      setSourceDocId("");
                      setDrafts(
                        extracted.candidates.map((item) => ({
                          ...item,
                          selected: !item.duplicate,
                        })),
                      );
                    } catch (cause) {
                      setError(
                        apiErrorMessage(cause, t("meetingKnowledge.failed"), t),
                      );
                    } finally {
                      setBusy(false);
                    }
                  })()
                }
              >
                {t("meetingKnowledge.extractTodos")}
              </Button>
              {drafts.length > 0 && (
                <>
                  <Typography.Text strong>
                    {t("meetingKnowledge.candidates")}
                  </Typography.Text>
                  {drafts.map((draft, index) => (
                    <Space
                      key={`${draft.title}-${index}`}
                      wrap
                      style={{ width: "100%" }}
                    >
                      <input
                        type="checkbox"
                        checked={draft.selected}
                        aria-label={draft.title}
                        onChange={(event) =>
                          setDrafts((current) =>
                            current.map((item, itemIndex) =>
                              itemIndex === index
                                ? { ...item, selected: event.target.checked }
                                : item,
                            ),
                          )
                        }
                      />
                      <Input
                        aria-label={t("meetingKnowledge.todoTitle")}
                        value={draft.title}
                        onChange={(event) =>
                          setDrafts((current) =>
                            current.map((item, itemIndex) =>
                              itemIndex === index
                                ? { ...item, title: event.target.value }
                                : item,
                            ),
                          )
                        }
                      />
                      <Input
                        aria-label={t("meetingKnowledge.todoOwner")}
                        value={draft.owner}
                        onChange={(event) =>
                          setDrafts((current) =>
                            current.map((item, itemIndex) =>
                              itemIndex === index
                                ? { ...item, owner: event.target.value }
                                : item,
                            ),
                          )
                        }
                      />
                      <Input
                        type="date"
                        aria-label={t("meetingKnowledge.todoDue")}
                        value={draft.due_date}
                        onChange={(event) =>
                          setDrafts((current) =>
                            current.map((item, itemIndex) =>
                              itemIndex === index
                                ? { ...item, due_date: event.target.value }
                                : item,
                            ),
                          )
                        }
                      />
                      {draft.duplicate && (
                        <Tag>{t("meetingKnowledge.duplicateTodo")}</Tag>
                      )}
                    </Space>
                  ))}
                  <Button
                    type="primary"
                    disabled={busy || selectedDrafts.length === 0}
                    onClick={() =>
                      void (async () => {
                        setBusy(true);
                        setError("");
                        try {
                          const saved = await meetingKnowledgeApi.confirmTodos(
                            selectedDrafts.map((item) => ({
                              title: item.title.trim(),
                              owner: item.owner.trim(),
                              due_date: item.due_date,
                              meeting_id: item.meeting_id,
                              source_doc_id: sourceDocId,
                              excerpt: item.excerpt,
                            })),
                          );
                          setNotice(
                            saved.skipped
                              ? t("meetingKnowledge.skippedTodos", {
                                  count: saved.skipped,
                                })
                              : "",
                          );
                          setDrafts([]);
                          await loadBoard();
                        } catch (cause) {
                          setError(
                            apiErrorMessage(
                              cause,
                              t("meetingKnowledge.failed"),
                              t,
                            ),
                          );
                        } finally {
                          setBusy(false);
                        }
                      })()
                    }
                  >
                    {t("meetingKnowledge.confirmTodos")}
                  </Button>
                </>
              )}
              {items.length === 0 ? (
                <Empty description={t("meetingKnowledge.todosEmpty")} />
              ) : (
                items.map((item) => (
                  <Space
                    key={item.id}
                    wrap
                    style={{
                      width: "100%",
                      padding: "8px 0",
                      background:
                        item.status === "done"
                          ? "transparent"
                          : "var(--fn-bg-elevated, transparent)",
                    }}
                  >
                    <Typography.Text delete={item.status === "done"}>
                      {item.title}
                    </Typography.Text>
                    <Typography.Text type="secondary">
                      {item.owner} · {item.due_date}
                    </Typography.Text>
                    <Tag>{kindLabel(item, t)}</Tag>
                    {item.status !== "done" && (
                      <>
                        <Button
                          size="small"
                          onClick={() =>
                            void meetingKnowledgeApi
                              .patchTodo(item.id, { postpone_days: 1 })
                              .then(() => loadBoard())
                              .catch((cause) =>
                                setError(
                                  apiErrorMessage(
                                    cause,
                                    t("meetingKnowledge.failed"),
                                    t,
                                  ),
                                ),
                              )
                          }
                        >
                          {t("meetingKnowledge.postpone")}
                        </Button>
                        <Button
                          size="small"
                          onClick={() =>
                            void meetingKnowledgeApi
                              .patchTodo(item.id, { status: "done" })
                              .then(() => loadBoard())
                              .catch((cause) =>
                                setError(
                                  apiErrorMessage(
                                    cause,
                                    t("meetingKnowledge.failed"),
                                    t,
                                  ),
                                ),
                              )
                          }
                        >
                          {t("meetingKnowledge.completeTodo")}
                        </Button>
                      </>
                    )}
                  </Space>
                ))
              )}
            </>
          )}
        </Space>
      </Modal>
    </>
  );
}
