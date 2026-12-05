import type { TFunction } from "i18next";
import { Tooltip } from "antd";
import cx from "classnames";
import { prefetchRoute } from "../routes/prefetch";
import type { NavItem } from "./sidebarNav";
import { playNavGlyphOnFocus, playNavGlyphOnPointer } from "./sidebarNavIcons";
import styles from "./Sidebar.module.less";

export default function SidebarCollapsedIconNav({
  items,
  selectedKey,
  onNavigate,
  role,
  hasUpdate,
  t,
}: {
  items: NavItem[];
  selectedKey: string;
  onNavigate: (path: string) => void;
  role: string | null;
  hasUpdate: boolean;
  t: TFunction<"translation", undefined>;
}) {
  return (
    <>
      {items.map((item) => {
        const active = selectedKey === item.key;
        const showUpdateBadge =
          item.key === "admin-advanced" && role === "admin" && hasUpdate;
        return (
          <Tooltip
            key={item.key}
            title={`${t(item.labelKey)}${
              showUpdateBadge
                ? ` (${t("nav.newVersionBadge", "有新版本")})`
                : item.badge
                ? ` (${item.badge})`
                : ""
            }`}
            placement="right"
            mouseEnterDelay={0.2}
          >
            <button
              type="button"
              className={styles.collapsedNavButton}
              aria-label={t(item.labelKey)}
              aria-current={active ? "page" : undefined}
              onPointerEnter={playNavGlyphOnPointer}
              onFocus={playNavGlyphOnFocus}
              onClick={() => onNavigate(item.path)}
              onMouseEnter={() => prefetchRoute(item.path)}
            >
              <span className={styles.navIcon} aria-hidden="true">
                {item.icon}
              </span>
              {showUpdateBadge ? (
                <span
                  className={cx(
                    styles.navUpdateBadge,
                    styles.navUpdateBadgeCollapsed,
                  )}
                >
                  {t("nav.newVersionBadgeShort", "新")}
                </span>
              ) : null}
              {item.badge && (
                <span
                  className="nav-badge-new nav-badge-new--collapsed"
                  style={{
                    position: "absolute",
                    top: 4,
                    right: 6,
                    zIndex: 2,
                    fontSize: 7,
                    fontWeight: 700,
                    width: 14,
                    height: 14,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    borderRadius: "50%",
                    lineHeight: 1,
                    pointerEvents: "none",
                  }}
                >
                  {item.badge.charAt(0).toUpperCase()}
                </span>
              )}
            </button>
          </Tooltip>
        );
      })}
    </>
  );
}
