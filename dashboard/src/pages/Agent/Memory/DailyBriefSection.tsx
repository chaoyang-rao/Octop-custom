import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Divider,
  Empty,
  Form,
  Modal,
  Select,
  Space,
  Spin,
  Switch,
  Tag,
  TimePicker,
} from "antd";
import dayjs from "dayjs";
import { useTranslation } from "react-i18next";
import { message } from "@/utils/antdMessage";
import api from "../../../api";
import type {
  UserBriefDryRunResult,
  UserBriefPreferences,
  UserBriefSubscription,
} from "../../../api/types";
import styles from "./ProactiveConfig.module.less";

interface Props {
  agentId: string;
}

export default function DailyBriefSection({ agentId }: Readonly<Props>) {
  const { t } = useTranslation();
  const [form] = Form.useForm();
  const [initialLoading, setInitialLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [extracting, setExtracting] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [pref, setPref] = useState<UserBriefPreferences | null>(null);
  const [suggested, setSuggested] = useState<UserBriefSubscription[]>([]);
  const [subscribed, setSubscribed] = useState<UserBriefSubscription[]>([]);
  const [digestCount, setDigestCount] = useState(0);
  const [previewResult, setPreviewResult] =
    useState<UserBriefDryRunResult | null>(null);

  const loadSubscriptions = useCallback(async () => {
    setRefreshing(true);
    try {
      const subRes = await api.listUserBriefSubscriptions(agentId);
      setSuggested(subRes.suggested || []);
      setSubscribed(subRes.subscribed || []);
      setDigestCount(subRes.digest_count || 0);
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.loadFailed", "加载每日早报配置失败"),
      );
    } finally {
      setRefreshing(false);
    }
  }, [agentId, t]);

  useEffect(() => {
    let cancelled = false;
    setInitialLoading(true);
    (async () => {
      try {
        const [prefRes, subRes] = await Promise.all([
          api.getUserBriefPreferences(agentId),
          api.listUserBriefSubscriptions(agentId),
        ]);
        if (cancelled) return;
        setPref(prefRes);
        setSuggested(subRes.suggested || []);
        setSubscribed(subRes.subscribed || []);
        setDigestCount(subRes.digest_count || 0);
        form.setFieldsValue({
          daily_brief_enabled: prefRes.daily_brief_enabled,
          push_time: dayjs(prefRes.push_time || "08:30", "HH:mm"),
          weekdays_only: prefRes.weekdays_only,
          only_on_anomaly: prefRes.only_on_anomaly,
          delivery_channel: prefRes.delivery_channel || "auto",
        });
      } catch (err) {
        if (!cancelled) {
          message.error(
            err instanceof Error
              ? err.message
              : t("dailyBrief.loadFailed", "加载每日早报配置失败"),
          );
        }
      } finally {
        if (!cancelled) setInitialLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [agentId, form, t]);

  const handleSave = async () => {
    try {
      const values = await form.validateFields();
      setSaving(true);
      const updated = await api.updateUserBriefPreferences(agentId, {
        daily_brief_enabled: Boolean(values.daily_brief_enabled),
        push_time: dayjs(values.push_time).format("HH:mm"),
        weekdays_only: Boolean(values.weekdays_only),
        only_on_anomaly: Boolean(values.only_on_anomaly),
        delivery_channel: values.delivery_channel,
      });
      setPref(updated);
      message.success(t("dailyBrief.saveSuccess", "每日早报设置已保存"));
    } catch (err) {
      if (err instanceof Error && "errorFields" in err) return;
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.saveFailed", "保存失败"),
      );
    } finally {
      setSaving(false);
    }
  };

  const handleConfirm = async (subscriptionId: string) => {
    try {
      await api.confirmUserBriefSubscription(agentId, subscriptionId);
      message.success(t("dailyBrief.confirmed", "已加入每日早报"));
      await loadSubscriptions();
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.actionFailed", "操作失败"),
      );
    }
  };

  const handleDismiss = async (subscriptionId: string) => {
    try {
      await api.dismissUserBriefSubscription(agentId, subscriptionId);
      message.info(t("dailyBrief.dismissed", "已忽略该建议，不再重复推荐"));
      await loadSubscriptions();
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.actionFailed", "操作失败"),
      );
    }
  };

  const handleRemove = async (subscriptionId: string) => {
    try {
      await api.deleteUserBriefSubscription(agentId, subscriptionId);
      message.success(t("dailyBrief.removed", "已移除订阅项"));
      await loadSubscriptions();
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.actionFailed", "操作失败"),
      );
    }
  };

  const handleExtract = async () => {
    setExtracting(true);
    try {
      await api.extractUserBriefDigests(agentId);
      message.success(t("dailyBrief.extracted", "已刷新高频提问沉淀"));
      await loadSubscriptions();
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.extractFailed", "刷新失败"),
      );
    } finally {
      setExtracting(false);
    }
  };

  const handleDryRun = async () => {
    setPreviewing(true);
    try {
      const res = await api.dryRunUserBrief(agentId, {
        live: false,
        include_suggested: true,
      });
      setPreviewResult(res);
    } catch (err) {
      message.error(
        err instanceof Error
          ? err.message
          : t("dailyBrief.previewFailed", "预演失败"),
      );
    } finally {
      setPreviewing(false);
    }
  };

  return (
    <div style={{ marginTop: 24 }}>
      <div className={styles.configHeader}>
        <div>
          <h3 className={styles.configTitle}>
            {t("dailyBrief.title", "个人每日早报与订阅建议")}
          </h3>
          <p className={styles.configDesc}>
            {t(
              "dailyBrief.description",
              "仅基于你本人在此专家下的高频提问沉淀，确认后按你的身份权限定时推送，严格按人隔离",
            )}
          </p>
        </div>
        <Space>
          <Button size="small" loading={extracting} onClick={handleExtract}>
            {t("dailyBrief.refreshDigests", "刷新高频建议")}
          </Button>
          <Button size="small" loading={previewing} onClick={handleDryRun}>
            {t("dailyBrief.dryRun", "预演早报")}
          </Button>
        </Space>
      </div>

      <Card className={styles.configCard}>
        <Spin spinning={initialLoading || refreshing}>
          <Form form={form} layout="vertical" className={styles.form}>
            <Form.Item
              label={t("dailyBrief.enabled", "开启每日早报推送")}
              name="daily_brief_enabled"
              valuePropName="checked"
              className={styles.switchItem}
            >
              <Switch />
            </Form.Item>

            <div className={styles.timeRangeRow}>
              <Form.Item
                label={t("dailyBrief.pushTime", "推送时间")}
                name="push_time"
                className={styles.timeRangeItem}
                rules={[
                  {
                    required: true,
                    message: t("dailyBrief.pushTimeRequired", "请选择推送时间"),
                  },
                ]}
              >
                <TimePicker
                  format="HH:mm"
                  style={{ width: "100%" }}
                  needConfirm={false}
                />
              </Form.Item>
              <Form.Item
                label={t("dailyBrief.channel", "投递通道")}
                name="delivery_channel"
                className={styles.timeRangeItem}
              >
                <Select
                  options={[
                    {
                      value: "auto",
                      label: t(
                        "dailyBrief.channelAuto",
                        "自动（优先飞书，其次网页）",
                      ),
                    },
                    {
                      value: "feishu",
                      label: t("dailyBrief.channelFeishu", "飞书"),
                    },
                    {
                      value: "web",
                      label: t("dailyBrief.channelWeb", "网页端"),
                    },
                  ]}
                />
              </Form.Item>
            </div>

            <div className={styles.timeRangeRow}>
              <Form.Item
                label={t("dailyBrief.weekdaysOnly", "仅工作日推送")}
                name="weekdays_only"
                valuePropName="checked"
                className={styles.switchItem}
              >
                <Switch />
              </Form.Item>
              <Form.Item
                label={t("dailyBrief.onlyOnAnomaly", "仅异常/滞后时推送")}
                name="only_on_anomaly"
                valuePropName="checked"
                className={styles.switchItem}
              >
                <Switch />
              </Form.Item>
            </div>
          </Form>

          <div className={styles.actions}>
            <Button type="primary" loading={saving} onClick={handleSave}>
              {t("common.save", "保存")}
            </Button>
            {pref?.timezone ? (
              <span style={{ fontSize: 12, opacity: 0.65 }}>
                {t("dailyBrief.metaSummary", {
                  timezone: pref.timezone,
                  count: digestCount,
                  defaultValue: `时区：${pref.timezone} · 已沉淀提问 ${digestCount} 条`,
                })}
              </span>
            ) : null}
          </div>

          <Divider style={{ margin: "16px 0" }} />

          <div style={{ marginBottom: 16 }}>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>
              {t("dailyBrief.suggestedTitle", "待确认订阅建议")} (
              {suggested.length})
            </div>
            {suggested.length === 0 ? (
              <Alert
                type="info"
                showIcon
                message={t(
                  "dailyBrief.suggestedEmpty",
                  "近 14 天同类高频提问达到 3 次后会自动出现在此处供你确认",
                )}
              />
            ) : (
              <Space direction="vertical" style={{ width: "100%" }}>
                {suggested.map((item) => (
                  <div
                    key={item.subscription_id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 12,
                      padding: "8px 12px",
                      border: "1px solid var(--ant-color-border-secondary)",
                      borderRadius: 8,
                    }}
                  >
                    <div>
                      <div style={{ fontWeight: 500 }}>
                        {item.template_title}{" "}
                        <Tag color="blue">
                          {t("dailyBrief.hitCount", {
                            count: item.hit_count,
                            defaultValue: `命中 ${item.hit_count} 次`,
                          })}
                        </Tag>
                      </div>
                      <div style={{ fontSize: 12, opacity: 0.7 }}>
                        {item.canonical_prompt}
                      </div>
                    </div>
                    <Space>
                      <Button
                        size="small"
                        type="primary"
                        onClick={() => handleConfirm(item.subscription_id)}
                      >
                        {t("dailyBrief.confirmBtn", "确认订阅")}
                      </Button>
                      <Button
                        size="small"
                        onClick={() => handleDismiss(item.subscription_id)}
                      >
                        {t("dailyBrief.dismissBtn", "不再推荐")}
                      </Button>
                    </Space>
                  </div>
                ))}
              </Space>
            )}
          </div>

          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>
              {t("dailyBrief.subscribedTitle", "已订阅早报项")} (
              {subscribed.length})
            </div>
            {subscribed.length === 0 ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={t(
                  "dailyBrief.subscribedEmpty",
                  "暂无已确认的每日早报项",
                )}
              />
            ) : (
              <Space direction="vertical" style={{ width: "100%" }}>
                {subscribed.map((item) => (
                  <div
                    key={item.subscription_id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 12,
                      padding: "8px 12px",
                      border: "1px solid var(--ant-color-border-secondary)",
                      borderRadius: 8,
                    }}
                  >
                    <div>
                      <div style={{ fontWeight: 500 }}>
                        {item.template_title}{" "}
                        <Tag color="green">
                          {t("dailyBrief.subscribedTag", "已订阅")}
                        </Tag>
                        {item.tool_blueprint.length > 0 ? (
                          <Tag>
                            {t("dailyBrief.blueprintCount", {
                              count: item.tool_blueprint.length,
                              defaultValue: `${item.tool_blueprint.length} 个工具骨架`,
                            })}
                          </Tag>
                        ) : null}
                      </div>
                      <div style={{ fontSize: 12, opacity: 0.7 }}>
                        {item.canonical_prompt}
                      </div>
                    </div>
                    <Button
                      size="small"
                      danger
                      onClick={() => handleRemove(item.subscription_id)}
                    >
                      {t("dailyBrief.removeBtn", "移除")}
                    </Button>
                  </div>
                ))}
              </Space>
            )}
          </div>
        </Spin>
      </Card>

      <Modal
        open={previewResult !== null}
        title={t("dailyBrief.previewModalTitle", {
          date: previewResult?.biz_date || "",
          defaultValue: `每日早报预演（不推送）· ${
            previewResult?.biz_date || ""
          }`,
        })}
        onCancel={() => setPreviewResult(null)}
        footer={[
          <Button key="close" onClick={() => setPreviewResult(null)}>
            {t("common.close", "关闭")}
          </Button>,
        ]}
        width={680}
      >
        {previewResult ? (
          <div>
            <Space style={{ marginBottom: 12 }}>
              <Tag>{previewResult.status}</Tag>
              <Tag color={previewResult.has_anomaly ? "red" : "green"}>
                {previewResult.has_anomaly
                  ? t("dailyBrief.hasAnomaly", "含异常/滞后关注")
                  : t("dailyBrief.allStable", "全部平稳")}
              </Tag>
              <Tag>
                {t("dailyBrief.channelTag", {
                  channel: previewResult.delivery_channel,
                  defaultValue: `通道：${previewResult.delivery_channel}`,
                })}
              </Tag>
            </Space>
            <pre
              style={{
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                background: "rgba(0,0,0,0.03)",
                padding: 12,
                borderRadius: 8,
                fontSize: 13,
              }}
            >
              {previewResult.brief_text ||
                t("dailyBrief.previewEmpty", "暂无可预演的订阅或建议项。")}
            </pre>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}
