import {
  Alert,
  Button,
  Collapse,
  Form,
  Input,
  InputNumber,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Typography,
} from "antd";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { request } from "../../api/request";
import { message } from "../../utils/antdMessage";
import { apiErrorMessage } from "../../utils/apiError";

interface State {
  etag: string;
  enabled: boolean;
  base_url: string;
  default_model: string;
  models: { id: string; enabled?: boolean; task?: string; retired?: boolean }[];
  stream_usage: boolean;
  max_output_tokens: number;
  requests_per_minute: number;
  concurrent_per_user: number;
  key_configured: boolean;
  capabilities?: Partial<Record<Capability, string>>;
}
const capabilityFields = [
  ["embedding", "models.embeddingModelsTab"],
  ["image", "companion.modelServiceImage"],
  ["video", "companion.modelServiceVideo"],
  ["stt", "companion.modelServiceStt"],
  ["tts", "companion.modelServiceTts"],
  ["tts_voice", "companion.modelServiceVoiceName"],
] as const;
type Capability = (typeof capabilityFields)[number][0];
const endpoint = "/enterprise/companion/admin/inference";

export default function InferenceAdmin() {
  const { t } = useTranslation();
  const [form] = Form.useForm();
  const [state, setState] = useState<State>();
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState("");
  async function load() {
    setBusy(true);
    setError("");
    try {
      const next = await request<State>(endpoint);
      setState(next);
      form.setFieldsValue(next);
      setDirty(false);
    } catch (e) {
      setError(apiErrorMessage(e, t("companion.modelServiceLoadFailed"), t));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    void load();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  async function syncCatalogue() {
    if (!state || dirty) return;
    setBusy(true);
    setError("");
    try {
      const next = await request<State>(endpoint + "/sync", {
        method: "POST",
        body: JSON.stringify({ expected_etag: state.etag }),
      });
      setState(next);
      form.setFieldsValue({ ...next, api_key: "" });
      setDirty(false);
      message.success(t("companion.modelServiceSaved"));
    } catch (error) {
      setError(apiErrorMessage(error, t("common.saveFailed"), t));
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    if (!state) return;
    let values;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    setBusy(true);
    setError("");
    try {
      const next = await request<State>(endpoint, {
        method: "PUT",
        body: JSON.stringify({
          expected_etag: state.etag,
          enabled: values.enabled,
          base_url: values.base_url,
          default_model: values.default_model,
          models: state.models,
          capabilities: Object.fromEntries(
            capabilityFields.map(([key]) => [
              key,
              String(values.capabilities?.[key] ?? "").trim(),
            ]),
          ),
          stream_usage: state.stream_usage,
          max_output_tokens: values.max_output_tokens,
          requests_per_minute: values.requests_per_minute,
          concurrent_per_user: values.concurrent_per_user,
          ...(values.api_key ? { api_key: values.api_key } : {}),
        }),
      });
      setState(next);
      form.setFieldsValue({ ...next, api_key: "" });
      setDirty(false);
      message.success(t("companion.modelServiceSaved"));
    } catch (e) {
      setError(apiErrorMessage(e, t("common.saveFailed"), t));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Space
      direction="vertical"
      size="large"
      style={{ width: "100%", maxWidth: 760 }}
    >
      <Alert type="info" showIcon message={t("companion.modelServiceHint")} />
      <Space wrap>
        <Button
          onClick={() => void syncCatalogue()}
          disabled={!state || busy || dirty}
        >
          {t("companion.modelServiceSync")}
        </Button>
        <Typography.Text type="secondary">
          {t("companion.modelServiceMapped", {
            count: state?.models.filter((model) => !model.retired).length ?? 0,
          })}
        </Typography.Text>
      </Space>
      <Typography.Text type="secondary">
        {t("companion.modelServiceSyncHint")}
      </Typography.Text>
      {dirty && (
        <Typography.Text type="secondary">
          {t("companion.modelServiceSaveFirst")}
        </Typography.Text>
      )}
      <Collapse
        items={[
          {
            key: "catalogue",
            label: t("companion.modelServiceCatalogue"),
            children: (
              <Table
                size="small"
                rowKey="id"
                dataSource={state?.models}
                pagination={{ pageSize: 12, showSizeChanger: false }}
                columns={[
                  {
                    title: t("companion.modelServiceModelId"),
                    dataIndex: "id",
                    ellipsis: true,
                  },
                  {
                    title: t("companion.modelServiceTask"),
                    dataIndex: "task",
                    width: 100,
                    render: (task: string) =>
                      t("companion.modelTask." + (task || "chat")),
                  },
                  {
                    title: t("common.enabled"),
                    width: 82,
                    render: (_, model) => (
                      <Switch
                        size="small"
                        checked={model.enabled !== false}
                        disabled={
                          busy ||
                          model.retired ||
                          model.id === state?.default_model
                        }
                        aria-label={model.id}
                        onChange={(enabled) => {
                          setDirty(true);
                          setState((current) =>
                            current
                              ? {
                                  ...current,
                                  models: current.models.map((item) =>
                                    item.id === model.id
                                      ? { ...item, enabled }
                                      : item,
                                  ),
                                }
                              : current,
                          );
                          if (!enabled)
                            for (const [kind] of capabilityFields)
                              if (
                                form.getFieldValue(["capabilities", kind]) ===
                                model.id
                              )
                                form.setFieldValue(["capabilities", kind], "");
                        }}
                      />
                    ),
                  },
                ]}
              />
            ),
          },
        ]}
      />
      {error && <Alert type="error" showIcon message={error} />}
      <Spin spinning={busy}>
        <Form
          form={form}
          layout="vertical"
          disabled={busy}
          onValuesChange={() => setDirty(true)}
        >
          <Form.Item
            name="enabled"
            label={t("companion.modelServiceEnabled")}
            valuePropName="checked"
          >
            <Switch />
          </Form.Item>
          <Form.Item name="base_url" label={t("companion.modelServiceOrigin")}>
            <Input />
          </Form.Item>
          <Form.Item
            name="api_key"
            label={t("companion.modelServiceKey")}
            extra={t(
              state?.key_configured
                ? "companion.modelServiceKeyKeep"
                : "companion.modelServiceKeyNeeded",
            )}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item
            name="default_model"
            label={t("companion.modelServiceDefault")}
          >
            <Select
              options={state?.models
                .filter(
                  (m) => m.enabled !== false && (!m.task || m.task === "chat"),
                )
                .map((m) => ({ value: m.id, label: m.id }))}
            />
          </Form.Item>
          <Form.Item
            name="max_output_tokens"
            label={t("companion.modelServiceOutput")}
          >
            <InputNumber min={256} max={65536} />
          </Form.Item>
          <Form.Item
            name="requests_per_minute"
            label={t("companion.modelServiceRate")}
          >
            <InputNumber min={1} max={300} />
          </Form.Item>
          <Form.Item
            name="concurrent_per_user"
            label={t("companion.modelServiceParallel")}
          >
            <InputNumber min={1} max={8} />
          </Form.Item>
          <Typography.Title level={5}>
            {t("companion.modelServiceAdditional")}
          </Typography.Title>
          <Typography.Paragraph type="secondary">
            {t("companion.modelServiceAdditionalHint")}
          </Typography.Paragraph>
          {capabilityFields.map(([key, label]) => (
            <Form.Item key={key} name={["capabilities", key]} label={t(label)}>
              {key === "tts_voice" ? (
                <Input maxLength={160} />
              ) : (
                <Select
                  allowClear
                  showSearch
                  optionFilterProp="label"
                  options={[
                    {
                      value: "",
                      label: t("companion.modelServiceUnpublished"),
                    },
                    ...(state?.models
                      .filter(
                        (model) =>
                          model.enabled !== false && model.task === key,
                      )
                      .map((model) => ({ value: model.id, label: model.id })) ??
                      []),
                  ]}
                />
              )}
            </Form.Item>
          ))}
          <Space>
            <Button
              type="primary"
              disabled={!state || busy}
              onClick={() => void save()}
            >
              {t("companion.saveModelService")}
            </Button>
            <Button onClick={() => void load()} disabled={busy}>
              {t("common.refresh")}
            </Button>
          </Space>
        </Form>
      </Spin>
      <Typography.Text type="secondary">
        {t("companion.modelServicePrivacy")}
      </Typography.Text>
    </Space>
  );
}
