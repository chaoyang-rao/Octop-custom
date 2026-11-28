import { useEffect, useMemo, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Select } from "antd";
import { useSearchParams } from "react-router-dom";
import { Group, IdCard, KeyRound, Network, Users } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import { TAB_ICON_SIZE } from "../../../components/TabLabel";
import { TabPanelHeader } from "../../Settings/AdvancedSettings/TabPanelHeader";
import RolesPanel from "./RolesPanel";
import GroupsPanel from "./GroupsPanel";
import UsersListPanel from "./UsersListPanel";
import SsoPanel from "./SsoPanel";
import LdapPanel from "./LdapPanel";
import OauthProviderCard from "./OauthProviderCard";
import { OAUTH_APP_PROVIDERS, type OauthAppKind } from "./oauthProviders";
import ForbiddenPage from "../../../components/ForbiddenPage";
import { useGatedSearchTabs } from "../../../hooks/useGatedSearchTabs";
import { USERS_TAB_PERMISSIONS } from "../../../utils/permissions";
import feishuIcon from "../../../assets/channels/feishu.svg";
import wecomIcon from "../../../assets/channels/wecom.svg";
import dingtalkIcon from "../../../assets/channels/dingtalk.svg";
import openidIcon from "../../../assets/providers/openid.svg";
import styles from "./index.module.less";

type TabKey = "local" | "roles" | "groups" | OauthAppKind | "oidc" | "ldap";

const OAUTH_BRAND_ICONS: Record<OauthAppKind, string> = {
  feishu: feishuIcon,
  wecom: wecomIcon,
  dingtalk: dingtalkIcon,
};

function BrandTabIcon({
  src,
  size = TAB_ICON_SIZE,
}: {
  src: string;
  size?: number;
}) {
  return <img src={src} alt="" width={size} height={size} draggable={false} />;
}

const TABS: TabBarItem<TabKey>[] = [
  { key: "local", labelKey: "adminUsers.tabLocal", icon: Users },
  { key: "roles", labelKey: "adminUsers.tabRoles", icon: IdCard },
  { key: "groups", labelKey: "adminUsers.tabGroups", icon: Group },
  {
    key: "feishu",
    labelKey: "adminUsers.tabFeishu",
    icon: <BrandTabIcon src={feishuIcon} />,
  },
  {
    key: "wecom",
    labelKey: "adminUsers.tabWecom",
    icon: <BrandTabIcon src={wecomIcon} />,
  },
  {
    key: "dingtalk",
    labelKey: "adminUsers.tabDingtalk",
    icon: <BrandTabIcon src={dingtalkIcon} />,
  },
  {
    key: "oidc",
    labelKey: "adminUsers.tabOidc",
    icon: <BrandTabIcon src={openidIcon} />,
  },
  {
    key: "ldap",
    labelKey: "adminUsers.tabLdap",
    icon: Network,
  },
];

function parseTab(raw: string | null): TabKey {
  if (raw === "roles") return "roles";
  if (raw === "groups") return "groups";
  if (
    raw === "feishu" ||
    raw === "wecom" ||
    raw === "dingtalk" ||
    raw === "oidc" ||
    raw === "ldap"
  ) {
    return raw;
  }
  // Legacy bookmark: combined SSO tab → OIDC.
  if (raw === "sso") return "oidc";
  return "local";
}

function OauthTabPanel({ kind }: { kind: OauthAppKind }) {
  const { t } = useTranslation();
  const provider = useMemo(
    () => OAUTH_APP_PROVIDERS.find((item) => item.kind === kind),
    [kind],
  );
  if (!provider) return null;

  return (
    <div className={styles.ssoPanel}>
      <TabPanelHeader
        icon={<BrandTabIcon src={OAUTH_BRAND_ICONS[kind]} size={22} />}
        title={t(provider.titleKey)}
        description={t(provider.descKey)}
      />
      <OauthProviderCard provider={provider} standalone />
    </div>
  );
}

export default function AdminUsersPage({
  identityOnly = false,
}: {
  identityOnly?: boolean;
}) {
  const { t } = useTranslation();
  const { allowedTabs, activeTab, forbidden, selectTab } = useGatedSearchTabs({
    tabs: TABS,
    tabPermissions: USERS_TAB_PERMISSIONS,
    parseTab,
    querylessKey: "local",
    queryKey: identityOnly ? "usersTab" : "tab",
  });

  const [searchParams, setSearchParams] = useSearchParams();
  useEffect(() => {
    const raw = searchParams.get("tab");
    if (
      !identityOnly ||
      searchParams.has("usersTab") ||
      !raw ||
      !(TABS.some((tab) => tab.key === raw) || raw === "sso")
    )
      return;
    const next = new URLSearchParams(searchParams);
    next.set("tab", "users");
    next.set("usersTab", parseTab(raw));
    setSearchParams(next, { replace: true });
  }, [identityOnly, searchParams, setSearchParams]);
  const authTabs = allowedTabs.filter(
    (tab) => !["local", "roles", "groups"].includes(tab.key),
  );
  const onAuthentication = authTabs.some((tab) => tab.key === activeTab);
  const primaryTabs: TabBarItem<string>[] = [
    ...allowedTabs.filter((tab) =>
      ["local", "roles", "groups"].includes(tab.key),
    ),
    ...(authTabs.length
      ? [
          {
            key: "authentication",
            labelKey: "adminUsers.loginSettings",
            icon: KeyRound,
          },
        ]
      : []),
  ];
  const navigation = (
    <div className={styles.usersNavigation}>
      <TabBar
        tabs={primaryTabs}
        activeKey={onAuthentication ? "authentication" : activeTab}
        onChange={(key) =>
          selectTab(
            key === "authentication"
              ? onAuthentication
                ? activeTab
                : authTabs[0].key
              : (key as TabKey),
          )
        }
      />
      {onAuthentication ? (
        <div className={styles.authToolbar}>
          <label id="user-auth-provider-label">
            {t("adminUsers.loginProvider")}
          </label>
          <Select
            aria-labelledby="user-auth-provider-label"
            value={activeTab}
            onChange={selectTab}
            options={authTabs.map((tab) => ({
              value: tab.key,
              label: t(tab.labelKey),
            }))}
          />
        </div>
      ) : null}
    </div>
  );
  if (forbidden) return <ForbiddenPage />;

  let body: ReactNode = (
    <UsersListPanel
      identityOnly={identityOnly}
      initialQuery={searchParams.get("userSearch") || ""}
    />
  );
  if (activeTab === "roles") {
    body = <RolesPanel />;
  } else if (activeTab === "groups") {
    body = <GroupsPanel />;
  } else if (activeTab === "oidc") {
    body = (
      <div className={styles.ssoPanel}>
        <TabPanelHeader
          icon={<BrandTabIcon src={openidIcon} size={22} />}
          title={t("adminSso.oidcTitle")}
          description={t("adminSso.oidcDesc")}
        />
        <SsoPanel />
      </div>
    );
  } else if (activeTab === "ldap") {
    body = (
      <div className={styles.ssoPanel}>
        <TabPanelHeader
          icon={<Network size={22} />}
          title={t("adminSso.ldapTitle")}
          description={t("adminSso.ldapDesc")}
        />
        <LdapPanel />
      </div>
    );
  } else if (
    activeTab === "feishu" ||
    activeTab === "wecom" ||
    activeTab === "dingtalk"
  ) {
    body = <OauthTabPanel kind={activeTab} />;
  }

  if (identityOnly)
    return (
      <section className={styles.embeddedUsers}>
        {navigation}
        <div className={styles.embeddedBody}>{body}</div>
      </section>
    );

  return (
    <PageShell.Tabbed
      title={t("pageShell.adminUsers.title")}
      subtitle={t("pageShell.adminUsers.subtitle")}
      tabBar={navigation}
    >
      {body}
    </PageShell.Tabbed>
  );
}
