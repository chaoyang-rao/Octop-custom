import type { ReactNode } from "react";
import type { OctopUser } from "../api/modules/auth";
import { navAllowed, userCan } from "../utils/permissions";
import { sidebarNavIcons } from "./sidebarNavIcons";

export const EXPANDED_WIDTH = 220;
export const COLLAPSED_WIDTH = 56;

const PERSONALIZATION_NAV_TABS = [
  { key: "skills", path: "/personalization/skills" },
  { key: "subagents", path: "/personalization/subagents" },
  { key: "tools", path: "/personalization/tools" },
  { key: "agent_plugins", path: "/personalization/plugins" },
  { key: "mbti", path: "/personalization/mbti" },
  { key: "memory", path: "/personalization/memory" },
] as const;

function personalizationNavPath(user: OctopUser | null): string {
  for (const tab of PERSONALIZATION_NAV_TABS) {
    if (userCan(user, tab.key)) return tab.path;
  }
  return PERSONALIZATION_NAV_TABS[0].path;
}

export interface NavItem {
  key: string;
  path: string;
  icon: ReactNode;
  labelKey: string;
  badge?: string;
}

export interface NavSection {
  /** Stable group id. Omitted for the ungrouped block at the top. */
  id?: string;
  /** Built-in label key. Omitted when {@link title} is set or the block is ungrouped. */
  groupKey?: string;
  /** User-defined group title. Wins over {@link groupKey}. */
  title?: string;
  items: NavItem[];
}

/** Every nav item key the sidebar can show. Keep in sync with `SIDEBAR_NAV_KEYS` in `octop.infra.users.preferences`. */
export const SIDEBAR_NAV_KEYS = [
  "chat",
  "boards",
  "conversations",
  "experts",
  "tasks",
  "task-queue",
  "token-usage",
  "companion",
  "personalization",
  "channels",
  "connectors",
  "account-connections",
  "mobile-access",
  "skill-packages",
  "knowledge-bases",
  "bridge",
  "workbench",
  "remote-desktop",
  "acp",
  "admin-users",
  "models",
  "admin-storage",
  "admin-plugins",
  "admin-security",
  "admin-advanced",
] as const;

export const BUILTIN_NAV_GROUP_IDS = ["settings", "control", "admin"] as const;

const BUILTIN_NAV_GROUP_LABEL_KEYS: Record<
  (typeof BUILTIN_NAV_GROUP_IDS)[number],
  string
> = {
  settings: "nav.settings",
  control: "nav.control",
  admin: "nav.admin",
};

export function isBuiltinNavGroupId(id: string): boolean {
  return (BUILTIN_NAV_GROUP_IDS as readonly string[]).includes(id);
}

export function builtinNavGroupLabelKey(id: string): string | null {
  if (!isBuiltinNavGroupId(id)) return null;
  return BUILTIN_NAV_GROUP_LABEL_KEYS[
    id as (typeof BUILTIN_NAV_GROUP_IDS)[number]
  ];
}

export function navSectionLabel(
  section: NavSection,
  translate: (key: string) => string,
): string {
  if (section.title) return section.title;
  if (section.groupKey) return translate(section.groupKey);
  return "";
}

/**
 * Catalog of nav item keys that live under settings / control / admin groups.
 * Permission-independent — used for pane/route helpers; visibility still
 * comes from {@link buildNavSections}.
 */
export const SIDEBAR_GROUPED_NAV_KEYS = [
  "personalization",
  "channels",
  "connectors",
  "account-connections",
  "mobile-access",
  "skill-packages",
  "knowledge-bases",
  "bridge",
  "workbench",
  "remote-desktop",
  "acp",
  "admin-users",
  "models",
  "admin-storage",
  "admin-plugins",
  "admin-security",
  "admin-advanced",
  "agent-config",
] as const;

const GROUPED_NAV_KEY_SET = new Set<string>(SIDEBAR_GROUPED_NAV_KEYS);

export function isGroupedNavKey(key: string): boolean {
  return GROUPED_NAV_KEY_SET.has(key);
}

export function buildNavSections(
  user: OctopUser | null,
  opts?: { mobileEnabled?: boolean },
): NavSection[] {
  const topItems: NavItem[] = [
    {
      key: "chat",
      path: "/chat",
      icon: sidebarNavIcons.chat,
      labelKey: "nav.chat",
    },
    {
      key: "boards",
      path: "/boards",
      icon: sidebarNavIcons.boards,
      labelKey: "nav.boards",
    },
    {
      key: "conversations",
      path: "/conversations",
      icon: sidebarNavIcons.conversations,
      labelKey: "nav.conversations",
    },
  ];
  if (navAllowed(user, "experts")) {
    topItems.push({
      key: "experts",
      path: "/experts",
      icon: sidebarNavIcons.experts,
      labelKey: "nav.experts",
    });
  }
  if (navAllowed(user, "tasks")) {
    topItems.push({
      key: "tasks",
      path: "/tasks",
      icon: sidebarNavIcons.tasks,
      labelKey: "nav.tasks",
    });
  }
  if (navAllowed(user, "tasks")) {
    topItems.push({
      key: "task-queue",
      path: "/task-queue",
      icon: sidebarNavIcons.taskQueue,
      labelKey: "nav.taskQueue",
    });
  }
  if (navAllowed(user, "token-usage")) {
    topItems.push({
      key: "token-usage",
      path: "/token-usage",
      icon: sidebarNavIcons.tokenUsage,
      labelKey: "nav.tokenUsage",
    });
  }
  const sections: NavSection[] = [{ items: topItems }];
  topItems.push({
    key: "companion",
    path: "/companion?autostart=1",
    icon: sidebarNavIcons.companion,
    labelKey: "nav.companion",
  });

  const settingsItems: NavItem[] = [];
  if (navAllowed(user, "personalization")) {
    settingsItems.push({
      key: "personalization",
      path: personalizationNavPath(user),
      icon: sidebarNavIcons.personalization,
      labelKey: "nav.personalization",
    });
  }
  if (navAllowed(user, "channels")) {
    settingsItems.push({
      key: "channels",
      path: "/personalization/channels",
      icon: sidebarNavIcons.channels,
      labelKey: "nav.channels",
    });
  }
  if (navAllowed(user, "connectors")) {
    settingsItems.push({
      key: "connectors",
      path: "/connectors",
      icon: sidebarNavIcons.connectors,
      labelKey: "nav.connectors",
    });
  }
  if (navAllowed(user, "connectors")) {
    settingsItems.push({
      key: "account-connections",
      path: "/account-connections",
      icon: sidebarNavIcons.accountConnections,
      labelKey: "nav.accountConnections",
    });
  }
  settingsItems.push({
    key: "mobile-access",
    path: "/mobile-access",
    icon: sidebarNavIcons.mobileAccess,
    labelKey: "nav.mobileAccess",
  });
  if (navAllowed(user, "skill-packages")) {
    settingsItems.push({
      key: "skill-packages",
      path: "/skill-packages",
      icon: sidebarNavIcons.skillPackages,
      labelKey: "nav.skillPackages",
    });
  }
  if (navAllowed(user, "knowledge-bases")) {
    settingsItems.push({
      key: "knowledge-bases",
      path: "/knowledge-bases",
      icon: sidebarNavIcons.knowledgeBases,
      labelKey: "nav.knowledgeBases",
    });
  }
  if (navAllowed(user, "bridge")) {
    settingsItems.push({
      key: "bridge",
      path: "/bridge",
      icon: sidebarNavIcons.bridge,
      labelKey: "nav.bridge",
    });
  }
  if (settingsItems.length > 0) {
    sections.push({
      id: "settings",
      groupKey: "nav.settings",
      items: settingsItems,
    });
  }

  const controlItems: NavItem[] = [];
  if (navAllowed(user, "workbench")) {
    controlItems.push({
      key: "workbench",
      path: "/workbench",
      icon: sidebarNavIcons.workbench,
      labelKey: "nav.workbench",
    });
  }
  // Server desktop + phone share one nav entry; phone tab also needs host capability.
  if (
    userCan(user, "desktop") ||
    (opts?.mobileEnabled && userCan(user, "mobile"))
  ) {
    controlItems.push({
      key: "remote-desktop",
      path: "/remote-desktop",
      icon: sidebarNavIcons.remoteDesktop,
      labelKey: "nav.remoteDesktop",
    });
  }
  // ACP: no module key this round — admin role only.
  if (navAllowed(user, "acp")) {
    controlItems.push({
      key: "acp",
      path: "/acp",
      icon: sidebarNavIcons.acp,
      labelKey: "nav.acp",
    });
  }
  if (controlItems.length > 0) {
    sections.push({
      id: "control",
      groupKey: "nav.control",
      items: controlItems,
    });
  }

  const adminItems: NavItem[] = [];
  if (navAllowed(user, "admin-users")) {
    adminItems.push({
      key: "admin-users",
      path: "/admin/users",
      icon: sidebarNavIcons.adminUsers,
      labelKey: "nav.adminUsers",
    });
  }
  if (navAllowed(user, "models")) {
    adminItems.push({
      key: "models",
      path: "/admin/models",
      icon: sidebarNavIcons.models,
      labelKey: "nav.models",
    });
  }
  if (navAllowed(user, "admin-storage")) {
    adminItems.push({
      key: "admin-storage",
      path: "/admin/backend",
      icon: sidebarNavIcons.adminStorage,
      labelKey: "nav.adminStorage",
    });
  }
  if (navAllowed(user, "admin-plugins")) {
    adminItems.push({
      key: "admin-plugins",
      path: "/admin/plugins",
      icon: sidebarNavIcons.adminPlugins,
      labelKey: "nav.adminPlugins",
    });
  }
  if (navAllowed(user, "admin-security")) {
    adminItems.push({
      key: "admin-security",
      path: "/admin/security",
      icon: sidebarNavIcons.adminSecurity,
      labelKey: "nav.security",
    });
  }
  if (navAllowed(user, "admin-advanced")) {
    adminItems.push({
      key: "admin-advanced",
      path: "/admin/advanced",
      icon: sidebarNavIcons.adminAdvanced,
      labelKey: "nav.adminAdvanced",
    });
  }
  if (adminItems.length > 0) {
    sections.push({ id: "admin", groupKey: "nav.admin", items: adminItems });
  }
  return sections;
}
