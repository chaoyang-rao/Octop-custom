import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Form,
  Input,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
} from "antd";
import { BookOpen } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useHref } from "react-router-dom";
import {
  meetingKnowledgeApi,
  type MeetingAdminState,
  type MeetingConfig,
  type MeetingRecord,
} from "../../api/modules/meetingKnowledge";
import { knowledgeBasesApi } from "../../api/modules/knowledgeBases";
import { memberAccessApi } from "../../api/modules/memberAccess";
import { userGroupsApi } from "../../api/modules/userGroups";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import { apiErrorMessage } from "../../utils/apiError";
import { saveBlobAsFile } from "../../utils/saveBlobAsFile";

export default function MeetingKnowledgeAdmin() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const zone = useServerTimezone();
  const [state, setState] = useState<MeetingAdminState | null>(null);
  const [bases, setBases] = useState<{ value: string; label: string }[]>([]);
  const [members, setMembers] = useState<{ value: number; label: string }[]>(
    [],
  );
  const [groups, setGroups] = useState<{ value: string; label: string }[]>([]);
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState("");
  const [token, setToken] = useState("");
  const savedBaseId = state?.config.kb_id;
  const linkedBaseHref = useHref({
    pathname: "/enterprise/knowledge",
    search: savedBaseId
      ? new URLSearchParams({ kb: savedBaseId }).toString()
      : "",
  });
  const [form] = Form.useForm<MeetingConfig>();
  const load = useCallback(async () => {
    setBusy(true);
    setError("");
    try {
      const [next, knowledge, people, teams] = await Promise.all([
        meetingKnowledgeApi.admin(),
        knowledgeBasesApi.list(),
        memberAccessApi.read(),
        userGroupsApi.list(),
      ]);
      setState(next);
      form.setFieldsValue(next.config);
      setDirty(false);
      setBases(
        knowledge
          .filter((base) => base.owner_user_id === user?.id)
          .map((base) => ({ value: base.id, label: base.name })),
      );
      setMembers(
        people.members
          .filter((member) => member.verified && !member.disabled)
          .map((member) => ({
            value: member.user_id,
            label: member.display_name || member.username,
          })),
      );
      setGroups(
        teams
          .filter((group) => group.enabled)
          .map((group) => ({ value: group.user_group_id, label: group.name })),
      );
    } catch (cause) {
      setError(apiErrorMessage(cause, t("meetingKnowledge.failed"), t));
    } finally {
      setBusy(false);
    }
  }, [form, t, user?.id]);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (!state?.etag) return;
    const timer = window.setInterval(() => {
      if (document.hidden || dirty || busy) return;
      meetingKnowledgeApi
        .admin()
        .then((next) =>
          setState((previous) =>
            previous ? { ...previous, meetings: next.meetings } : previous,
          ),
        )
        .catch(() => {});
    }, 15000);
    return () => window.clearInterval(timer);
  }, [dirty, busy, state?.etag]);

  const run = async (op: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await op();
    } catch (cause) {
      setError(apiErrorMessage(cause, t("meetingKnowledge.failed"), t));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Space wrap style={{ width: "100%", justifyContent: "space-between" }}>
        <Typography.Title level={4} style={{ margin: 0 }}>
          {t("meetingKnowledge.title")}
        </Typography.Title>
        {savedBaseId && (
          <Button href={linkedBaseHref} icon={<BookOpen size={15} />}>
            {t("meetingKnowledge.openLinkedBase")}
          </Button>
        )}
      </Space>
      <Alert type="info" showIcon message={t("meetingKnowledge.serverHint")} />
      {error && <Alert type="error" showIcon message={error} />}
      <Form
        form={form}
        layout="vertical"
        disabled={busy || !state}
        onValuesChange={() => setDirty(true)}
        onFinish={(values) =>
          void run(async () => {
            if (!state) return;
            const next = await meetingKnowledgeApi.save(
              { ...state.config, ...values },
              state.etag,
            );
            setState(next);
            form.setFieldsValue(next.config);
            setDirty(false);
          })
        }
      >
        <Form.Item
          name="name"
          label={t("meetingKnowledge.name")}
          rules={[{ required: true }]}
        >
          <Input maxLength={100} />
        </Form.Item>
        <Form.Item
          name="kb_id"
          label={t("meetingKnowledge.destination")}
          rules={[{ required: true }]}
        >
          <Select
            options={bases}
            placeholder={t("meetingKnowledge.selectBase")}
          />
        </Form.Item>
        {!bases.length && (
          <Alert
            type="warning"
            message={t("meetingKnowledge.prepareBase")}
            action={
              <Button href="/enterprise/knowledge">
                {t("meetingKnowledge.openBase")}
              </Button>
            }
          />
        )}
        <Form.Item name="group_ids" label={t("meetingKnowledge.groups")}>
          <Select mode="multiple" options={groups} />
        </Form.Item>
        <Form.Item name="user_ids" label={t("meetingKnowledge.members")}>
          <Select mode="multiple" options={members} />
        </Form.Item>
        <Form.Item
          name="enabled"
          label={t("meetingKnowledge.enable")}
          valuePropName="checked"
        >
          <Switch />
        </Form.Item>
        <Space wrap>
          <Button type="primary" htmlType="submit" loading={busy}>
            {t("common.save")}
          </Button>
          <Button disabled={busy || dirty} onClick={() => void load()}>
            {t("common.refresh")}
          </Button>
        </Space>
      </Form>
      <Typography.Title level={5}>
        {t("meetingKnowledge.obsidian")}
      </Typography.Title>
      <Typography.Paragraph type="secondary">
        {t("meetingKnowledge.obsidianHint")}
      </Typography.Paragraph>
      <Space wrap>
        <Button
          disabled={busy}
          onClick={() =>
            void run(async () => {
              saveBlobAsFile(
                await meetingKnowledgeApi.plugin(),
                "octop-meeting-vault.zip",
              );
            })
          }
        >
          {t("meetingKnowledge.plugin")}
        </Button>
        <Button
          disabled={busy || !state?.config.enabled}
          onClick={() =>
            void run(async () => {
              if (token) await meetingKnowledgeApi.revokeToken(token);
              setToken((await meetingKnowledgeApi.issueToken()).token);
            })
          }
        >
          {t("meetingKnowledge.createToken")}
        </Button>
        {token && (
          <Button
            onClick={() =>
              void run(async () => {
                await meetingKnowledgeApi.revokeToken(token);
                setToken("");
              })
            }
          >
            {t("meetingKnowledge.revokeToken")}
          </Button>
        )}
      </Space>
      {token && (
        <Alert
          type="success"
          message={t("meetingKnowledge.tokenHint")}
          description={
            <Typography.Text copyable={{ text: token }}>
              {token}
            </Typography.Text>
          }
        />
      )}
      <Table<MeetingRecord>
        rowKey="id"
        dataSource={state?.meetings || []}
        size="small"
        pagination={{ pageSize: 10 }}
        scroll={{ x: 650 }}
        columns={[
          { title: t("meetingKnowledge.meeting"), dataIndex: "meeting_id" },
          {
            title: t("meetingKnowledge.status"),
            dataIndex: "status",
            render: (value: string) => (
              <Tag>{t(`meetingKnowledge.states.${value}`, value)}</Tag>
            ),
          },
          { title: t("meetingKnowledge.sources"), dataIndex: "source_count" },
          {
            title: t("meetingKnowledge.sentences"),
            dataIndex: "sentence_count",
            render: (value: number | null) => value ?? "—",
          },
          {
            title: t("meetingKnowledge.updated"),
            dataIndex: "updated_at",
            render: (value: number) => formatServerDateTime(value, zone),
          },
          {
            title: t("common.actions"),
            render: (_, row) => (
              <Space>
                {row.summary_doc_id && (
                  <Button
                    type="link"
                    href={`/enterprise/knowledge?kb=${encodeURIComponent(
                      state?.config.kb_id || "",
                    )}&doc=${encodeURIComponent(row.summary_doc_id)}`}
                  >
                    {t("meetingKnowledge.view")}
                  </Button>
                )}
                {["failed", "index_failed"].includes(row.status) && (
                  <Button
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        await meetingKnowledgeApi.retry(row.id);
                        await load();
                      })
                    }
                  >
                    {t("common.retry")}
                  </Button>
                )}
              </Space>
            ),
          },
        ]}
      />
    </Space>
  );
}
