import { Button, Select, Spin, Tabs, Tooltip, type TabsProps } from "antd";
import {
  CircleHelp,
  BarChart3,
  Bot,
  Layers3,
  Cpu,
  PackageCheck,
  ShieldCheck,
  UsersRound,
  Activity,
  UserRoundCheck,
} from "lucide-react";
import { lazy, Suspense } from "react";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import TabLabel from "../../components/TabLabel";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { useIsMobile } from "../../hooks/useIsMobile";
import FeedbackTabTitle from "../Feedback/FeedbackTabTitle";
const FeedbackAdmin = lazy(() => import("../Feedback/FeedbackAdmin"));
const ChatFaultAdmin = lazy(() => import("../Feedback/ChatFaultAdmin"));
import styles from "./EnterpriseAdmin.module.less";

const UsersPage = lazy(() => import("../Admin/Users"));
const MeetingKnowledgeAdmin = lazy(
  () => import("../EnterpriseResources/MeetingKnowledgeAdmin"),
);

const EnterpriseResourceAdmin = lazy(
  () => import("../EnterpriseResources/Admin"),
);
const MemberAccessAdmin = lazy(
  () => import("../EnterpriseResources/MemberAccessAdmin"),
);

const InferenceAdmin = lazy(
  () => import("../EnterpriseResources/InferenceAdmin"),
);
const CompanyModelUsage = lazy(
  () => import("../Control/TokenUsage/CompanyModelUsage"),
);
const ClientUpdateAdmin = lazy(
  () => import("../EnterpriseResources/ClientUpdateAdmin"),
);

export default function EnterpriseAdmin() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const isMobile = useIsMobile();
  const [searchParams, setSearchParams] = useSearchParams();
  const items: NonNullable<TabsProps["items"]> = [
    {
      key: "users",
      label: <TabLabel icon={UsersRound}>{t("enterprise.manage")}</TabLabel>,
      children: (
        <Suspense fallback={<Spin />}>
          <UsersPage identityOnly />
        </Suspense>
      ),
    },
    ...(user?.role === "admin"
      ? [
          {
            key: "member-access",
            label: (
              <TabLabel icon={UserRoundCheck}>
                {t("memberAccess.title")}
              </TabLabel>
            ),
            children: (
              <Suspense fallback={<Spin />}>
                <MemberAccessAdmin />
              </Suspense>
            ),
          },
          {
            key: "experts",
            label: (
              <TabLabel icon={Bot}>
                {t("enterpriseResources.expertsTitle")}
              </TabLabel>
            ),
            destroyOnHidden: true,
            children: (
              <Suspense fallback={<Spin />}>
                <EnterpriseResourceAdmin resourceKind="expert" />
              </Suspense>
            ),
          },
          {
            key: "skills",
            label: (
              <TabLabel icon={Layers3}>
                {t("enterpriseResources.skillsTitle")}
              </TabLabel>
            ),
            destroyOnHidden: true,
            children: (
              <Suspense fallback={<Spin />}>
                <EnterpriseResourceAdmin resourceKind="skill" />
              </Suspense>
            ),
          },
          {
            key: "meeting-knowledge",
            label: (
              <TabLabel icon={Layers3}>{t("meetingKnowledge.title")}</TabLabel>
            ),
            destroyOnHidden: true,
            children: (
              <Suspense fallback={<Spin />}>
                <MeetingKnowledgeAdmin />
              </Suspense>
            ),
          },
          {
            key: "inference",
            label: (
              <TabLabel icon={Cpu}>{t("companion.modelServiceTitle")}</TabLabel>
            ),
            children: (
              <Suspense fallback={<Spin />}>
                <InferenceAdmin />
              </Suspense>
            ),
          },
          {
            key: "feedback",
            label: <FeedbackTabTitle />,
            children: (
              <Suspense fallback={<Spin />}>
                <FeedbackAdmin company />
              </Suspense>
            ),
          },
          {
            key: "chat-faults",
            label: (
              <TabLabel icon={Activity}>{t("feedback.faultsTitle")}</TabLabel>
            ),
            destroyOnHidden: true,
            children: (
              <Suspense fallback={<Spin />}>
                <ChatFaultAdmin
                  key={searchParams.get("feedback")}
                  feedbackId={searchParams.get("feedback") ?? undefined}
                />
              </Suspense>
            ),
          },
          {
            key: "client-updates",
            label: (
              <TabLabel icon={PackageCheck}>
                {t("clientUpdates.title")}
              </TabLabel>
            ),
            children: (
              <Suspense fallback={<Spin />}>
                <ClientUpdateAdmin />
              </Suspense>
            ),
          },
        ]
      : []),
    {
      key: "company-usage",
      label: <TabLabel icon={BarChart3}>{t("companyUsage.title")}</TabLabel>,
      children: (
        <Suspense fallback={<Spin />}>
          <CompanyModelUsage
            active={searchParams.get("tab") === "company-usage"}
          />
        </Suspense>
      ),
    },
  ];
  const requested = searchParams.get("tab") ?? "";
  const legacyUserTabs = [
    "local",
    "roles",
    "groups",
    "feishu",
    "wecom",
    "dingtalk",
    "oidc",
    "ldap",
    "sso",
  ];
  const activeKey = items.some((item) => item.key === requested)
    ? requested
    : legacyUserTabs.includes(requested)
    ? "users"
    : user?.role === "admin"
    ? "member-access"
    : "users";
  const selectSection = (key: string) => {
    const next = new URLSearchParams(searchParams);
    next.set("tab", key);
    if (key !== "chat-faults") next.delete("feedback");
    setSearchParams(next);
  };
  return (
    <main className={styles.page} aria-labelledby="enterprise-center-title">
      <div className={styles.frame}>
        <header className={styles.header}>
          <div className={styles.intro}>
            <span className={styles.mark} aria-hidden="true">
              <ShieldCheck size={23} />
            </span>
            <div>
              <h1 id="enterprise-center-title">
                {t("enterprise.centerTitle")}
              </h1>
              <Tooltip title={t("enterprise.manageHint")}>
                <Button
                  type="text"
                  className={styles.help}
                  aria-label={t("enterprise.aboutCenter")}
                  icon={<CircleHelp size={16} />}
                />
              </Tooltip>
            </div>
          </div>
        </header>
        <Tabs
          className={styles.tabs}
          more={{ trigger: "click" }}
          id="enterprise-admin"
          activeKey={activeKey}
          onChange={selectSection}
          renderTabBar={(props) =>
            isMobile ? (
              <div className={styles.primaryNav}>
                <span
                  id={`${props.id}-tab-${props.activeKey}`}
                  className={styles.srOnly}
                >
                  {items.find((item) => item.key === props.activeKey)?.label}
                </span>
                <Select
                  className={styles.primarySelect}
                  aria-label={t("enterprise.sections")}
                  value={props.activeKey}
                  options={items.map((item) => ({
                    value: item.key,
                    label: item.label,
                  }))}
                  onChange={selectSection}
                />
              </div>
            ) : (
              <div
                className={styles.primaryNav}
                role="tablist"
                aria-label={t("enterprise.sections")}
              >
                {items.map((item, index) => (
                  <button
                    key={item.key}
                    id={`${props.id}-tab-${item.key}`}
                    type="button"
                    role="tab"
                    aria-selected={item.key === props.activeKey}
                    aria-controls={`${props.id}-panel-${item.key}`}
                    tabIndex={item.key === props.activeKey ? 0 : -1}
                    className={styles.primaryTab}
                    onClick={(event) => props.onTabClick(item.key, event)}
                    onKeyDown={(event) => {
                      const target =
                        event.key === "Home"
                          ? 0
                          : event.key === "End"
                          ? items.length - 1
                          : event.key === "ArrowRight"
                          ? (index + 1) % items.length
                          : event.key === "ArrowLeft"
                          ? (index - 1 + items.length) % items.length
                          : -1;
                      if (target < 0) return;
                      event.preventDefault();
                      const buttons =
                        event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>(
                          '[role="tab"]',
                        );
                      buttons?.[target]?.focus();
                      props.onTabClick(items[target].key, event);
                    }}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            )
          }
          items={items}
        />
      </div>
    </main>
  );
}
