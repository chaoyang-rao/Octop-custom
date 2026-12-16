import { Alert, App, Button, Form, Input, Modal, Select } from "antd";
import { CalendarClock, MessageSquare } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { octopCronApi } from "../../api/modules/cronjob";
import type { OctopCronRow } from "../../api/types/cronjob";
import { useAgent } from "../../context/AgentContext";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { copyText } from "../../utils/copyText";
import { userCan } from "../../utils/permissions";
import { isRemoteShadowAgent } from "../../utils/remoteExpert";
import { useSkillDisplayName } from "../Agent/Skills/skillDisplayNames";
import { useSkills } from "../Agent/Skills/useSkills";
import { readInputDraft, writeInputDraft } from "../Chat/hooks/chatStore";
import { channelFromSessionKey } from "../Control/CronJobs/cronDisplay";
import type { SmartConfig } from "./types";
import styles from "./Smart.module.less";

const key = "boards.smart.";
export type ActionTarget = Pick<
  SmartConfig,
  "agentId" | "skill" | "cronId" | "prompt"
>;

function useEligible(automation: boolean) {
  const { agents = [] } = useAgent();
  const user = useCurrentUser();
  return agents.filter(
    (a) =>
      !isRemoteShadowAgent(a) &&
      a.kind !== "team" &&
      (automation
        ? userCan(user, "tasks") && a.is_owner === true
        : a.state === "running"),
  );
}

export function ActionFields({
  automation,
  target,
  setTarget,
  onLeave,
}: {
  automation: boolean;
  target: ActionTarget;
  setTarget: (next: ActionTarget) => void;
  onLeave: () => void;
}) {
  const { t } = useTranslation();
  const { setActiveAgent } = useAgent();
  const navigate = useNavigate();
  const agents = useEligible(automation);
  const id = agents.find((a) => a.agent_id === target.agentId)?.agent_id;
  const user = useCurrentUser();
  const canSkills = userCan(user, "skills") && !automation;
  const { skills, loading } = useSkills(id ?? null, {
    enabled: canSkills && !!id,
  });
  const skillName = useSkillDisplayName();
  const [jobs, setJobs] = useState<OctopCronRow[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!automation || !id) return;
    let active = true;
    setJobs(undefined);
    setFailed(false);
    octopCronApi
      .list(id)
      .then((rows) => {
        if (active) setJobs(rows.filter((r) => r.agent_id === id));
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [id, automation]);
  return (
    <>
      <Form.Item
        label={t(key + "agent")}
        htmlFor="action-agent"
        extra={!agents.length ? t(key + "noAgent") : undefined}
      >
        <Select
          id="action-agent"
          showSearch
          optionFilterProp="label"
          value={id}
          options={agents.map((a) => ({ label: a.name, value: a.agent_id }))}
          onChange={(agentId) => setTarget({ agentId, prompt: target.prompt })}
        />
      </Form.Item>
      {automation && id && (
        <Form.Item label={t(key + "task")} htmlFor="action-task">
          <Select
            id="action-task"
            loading={!jobs && !failed}
            disabled={!jobs?.length}
            value={target.cronId}
            showSearch
            optionFilterProp="label"
            options={jobs?.map((row) => ({
              label: row.name || row.id,
              value: row.id,
            }))}
            onChange={(cronId) => setTarget({ ...target, cronId })}
          />
          {failed && <div role="alert">{t(key + "actionUnavailable")}</div>}
          {jobs && !jobs.length && <div>{t(key + "noTask")}</div>}
          <Button
            type="link"
            onClick={() => {
              onLeave();
              setActiveAgent(id);
              navigate("/tasks");
            }}
          >
            {t(key + "openTasks")}
          </Button>
        </Form.Item>
      )}
      {!automation && (
        <>
          {id && canSkills && (
            <Form.Item label={t(key + "skill")} htmlFor="action-skill">
              <Select
                id="action-skill"
                loading={loading}
                value={target.skill}
                allowClear
                showSearch
                optionFilterProp="label"
                options={skills
                  .filter((s) => s.enabled)
                  .map((s) => ({ label: skillName(s), value: s.slug }))}
                onChange={(skill) => setTarget({ ...target, skill })}
              />
            </Form.Item>
          )}
          <Form.Item label={t(key + "instructionText")} htmlFor="action-text">
            <Input.TextArea
              id="action-text"
              value={target.prompt}
              onChange={(e) => setTarget({ ...target, prompt: e.target.value })}
              placeholder={t(key + "skillOnly")}
              maxLength={1200}
              autoSize={{ minRows: 2, maxRows: 6 }}
            />
          </Form.Item>
        </>
      )}
    </>
  );
}

export function LinkedAction({
  smart,
  title,
}: {
  smart: SmartConfig;
  title: string;
}) {
  const { t } = useTranslation();
  const { message, modal } = App.useApp();
  const navigate = useNavigate();
  const automation = smart.action === "automation";
  const agent = useEligible(automation).find(
    (a) => a.agent_id === smart.agentId,
  );
  const [busy, setBusy] = useState(false);
  const [job, setJob] = useState<OctopCronRow>();
  const [changed, setChanged] = useState(false);
  const { cronId, skill } = smart;
  const instruction = [skill ? "/" + skill : "", smart.prompt]
    .filter(Boolean)
    .join(" ");
  if (
    !agent ||
    (automation
      ? !cronId || !/^[a-zA-Z0-9_-]+$/.test(cronId)
      : !instruction.trim())
  )
    return (
      <span className={styles.warning}>{t(key + "actionUnavailable")}</span>
    );
  const id = agent.agent_id;
  const channel = job?.session_key.includes(":")
    ? channelFromSessionKey(job.session_key)
    : "";
  function openExpert() {
    if (readInputDraft(id, null)) {
      modal.confirm({
        title: t(key + "draft"),
        content: (
          <div className={styles.answer}>
            {t(key + "draftHint")}
            <p>{instruction}</p>
          </div>
        ),
        okText: t(key + "copyInstruction"),
        cancelText: t("common.cancel"),
        onOk: async () => {
          if (await copyText(instruction)) message.success(t(key + "copied"));
          else message.error(t(key + "copyFailed"));
        },
      });
      return;
    }
    // The chat is kept alive across routes. Its per-agent draft is restored after a route change.
    writeInputDraft(id, null, instruction);
    navigate("/chat/" + encodeURIComponent(id), {
      state: { newChat: true, prefillInput: instruction },
    });
  }
  async function inspect(run = false) {
    if (busy || !cronId) return;
    setBusy(true);
    try {
      const current = await octopCronApi.get(id, cronId);
      if (current.id !== cronId || current.agent_id !== id) throw Error();
      const config = (r: OctopCronRow) =>
        JSON.stringify([
          r.name,
          r.prompt,
          r.trigger,
          r.session_key,
          r.fresh_thread,
          r.model,
          r.task_type,
          r.enabled,
          r.mcp_servers,
        ]);
      if (run && job && config(current) === config(job)) {
        await octopCronApi.runNow(id, cronId);
        setJob(undefined);
        message.success(t(key + "submitted"));
      } else {
        setChanged(run);
        setJob(current);
      }
    } catch {
      setJob(undefined);
      message.error(t(key + "actionUnavailable"));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className={styles.smart}>
      <Button
        className={styles.action}
        type="primary"
        loading={busy && !job}
        icon={
          automation ? <CalendarClock size={15} /> : <MessageSquare size={15} />
        }
        onClick={automation ? () => void inspect() : openExpert}
      >
        {title}
      </Button>
      <span className={styles.secondary}>
        {agent.name}
        {skill ? " · /" + skill : ""} ·{" "}
        {t(key + (automation ? "automation" : "sendManually"))}
      </span>
      {job && (
        <Modal
          open
          title={t(key + "confirmTitle")}
          onOk={() => void inspect(true)}
          onCancel={() => {
            if (!busy) setJob(undefined);
          }}
          confirmLoading={busy}
          okText={t(key + "confirmRun")}
          cancelText={t("common.cancel")}
        >
          <div className={styles.chat}>
            {changed && (
              <Alert type="warning" showIcon message={t(key + "taskChanged")} />
            )}
            <strong>
              {agent.name} · {job.name || job.id}
            </strong>
            <Alert
              showIcon
              type={channel === "dashboard" ? "info" : "warning"}
              message={t(
                key +
                  (channel === "dashboard"
                    ? "localOnly"
                    : channel
                    ? "delivers"
                    : "deliveryUnknown"),
                { channel },
              )}
              description={
                job.task_type === "agent" ? t(key + "toolCaution") : undefined
              }
            />
            <div>
              {t(key + "session")} · {job.session_key}
            </div>
            {job.fresh_thread && <div>{t(key + "newThread")}</div>}
            <div>
              {t(key + "schedule")} · {job.trigger}
            </div>
            <div className={styles.result}>{job.prompt}</div>
          </div>
        </Modal>
      )}
    </div>
  );
}
