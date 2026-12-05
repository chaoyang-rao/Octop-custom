import { useEffect, useState } from "react";
import { Alert, Button, Input, Modal, Space, Table, Typography } from "antd";
import { useTranslation } from "react-i18next";
import {
  conversationsApi,
  type Conversation,
} from "../../../api/modules/conversations";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { archiveConversations } from "../utils/archiveConversation";

/** Selection is scoped to one expert; history is archived through the owned-chat API. */
export default function ExpertSessionArchiveModal({
  agentId,
  open,
  onClose,
}: {
  agentId: string;
  open: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<Conversation[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    setSelected([]);
    setQuery("");
    setOffset(0);
    setRows([]);
    setError("");
  }, [open, agentId]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    const timer = window.setTimeout(() => {
      conversationsApi
        .list({ agent_id: agentId, archived: false, query, offset })
        .then((result) => {
          if (cancelled) return;
          setRows(result.conversations);
          setHasMore(result.has_more);
        })
        .catch((cause) => {
          if (!cancelled)
            setError(
              apiErrorMessage(cause, t("conversationLibrary.actionFailed"), t),
            );
        })
        .finally(() => {
          if (!cancelled) setLoading(false);
        });
    }, 200);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [open, agentId, query, offset, revision, t]);

  const archive = async () => {
    setWorking(true);
    setError("");
    const { archivedIds, errors } = await archiveConversations(selected);
    setSelected((ids) => ids.filter((id) => !archivedIds.has(id)));
    if (archivedIds.size)
      message.success(
        t("conversationLibrary.batchArchived", { count: archivedIds.size }),
      );
    if (errors.length)
      setError(
        apiErrorMessage(errors[0], t("conversationLibrary.actionFailed"), t),
      );
    setOffset(0);
    setRevision((value) => value + 1);
    setWorking(false);
  };

  return (
    <Modal
      open={open}
      title={t("conversationLibrary.batchArchive")}
      width={720}
      style={{ top: 24 }}
      styles={{
        body: { maxHeight: "calc(100dvh - 180px)", overflowY: "auto" },
      }}
      onCancel={onClose}
      closable={!working}
      maskClosable={!working}
      keyboard={!working}
      footer={
        <Space wrap>
          <Button disabled={working} onClick={onClose}>
            {t("common.close")}
          </Button>
          <Button
            type="primary"
            loading={working}
            disabled={!selected.length || loading}
            onClick={() => void archive()}
          >
            {t("conversationLibrary.archiveSelected", {
              count: selected.length,
            })}
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" style={{ width: "100%" }} size="middle">
        <Typography.Text type="secondary">
          {t("conversationLibrary.batchArchiveHint")}
        </Typography.Text>
        <Input.Search
          aria-label={t("conversationLibrary.searchConversations")}
          placeholder={t("conversationLibrary.searchConversations")}
          value={query}
          disabled={working}
          allowClear
          onChange={(event) => {
            setQuery(event.target.value);
            setOffset(0);
          }}
        />
        {error && <Alert type="error" message={error} showIcon />}
        <Table<Conversation>
          size="small"
          rowKey="thread_id"
          dataSource={rows}
          loading={loading}
          pagination={false}
          scroll={{ y: "min(360px, calc(100dvh - 320px))" }}
          rowSelection={{
            selectedRowKeys: selected,
            preserveSelectedRowKeys: true,
            onChange: (keys) => setSelected(keys.map(String)),
            getCheckboxProps: (row) => ({
              disabled: working,
              "aria-label": t("conversationLibrary.selectConversation", {
                title: row.title || t("chatWelcome.newChat"),
              }),
            }),
          }}
          columns={[
            {
              title: t("conversationLibrary.conversation"),
              dataIndex: "title",
              render: (title: string | null) =>
                title || t("chatWelcome.newChat"),
            },
            {
              title: t("conversationLibrary.project"),
              dataIndex: "project_name",
              width: "30%",
              render: (project: string | null) => project || "—",
            },
          ]}
        />
        <Space>
          <Button
            disabled={offset === 0 || working || loading}
            onClick={() => setOffset(Math.max(0, offset - 50))}
          >
            {t("conversationLibrary.previousPage")}
          </Button>
          <Typography.Text>{Math.floor(offset / 50) + 1}</Typography.Text>
          <Button
            disabled={!hasMore || working || loading}
            onClick={() => setOffset(offset + 50)}
          >
            {t("conversationLibrary.nextPage")}
          </Button>
        </Space>
      </Space>
    </Modal>
  );
}
