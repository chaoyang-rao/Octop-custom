import { Bell, CheckCheck, ChevronDown, X } from "lucide-react";
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useTranslation } from "react-i18next";
import { ExpertIcon } from "../../pages/Experts/components/iconForName";
import styles from "./index.module.less";

export interface ExpertNotice {
  id: string;
  agentId: string;
  threadId: string;
  name: string;
  text: string;
  count: number;
  color?: string;
  iconUrl?: string | null;
  iconName?: string | null;
}

export default function DashboardPushShelf({
  notices,
  onOpen,
  onDismiss,
  onClear,
}: {
  notices: ExpertNotice[];
  onOpen: (notice: ExpertNotice) => void;
  onDismiss: (id: string) => void;
  onClear: () => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const pinned = useRef(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const skipFocus = useRef(false);
  const count = notices.reduce((total, notice) => total + notice.count, 0);

  useEffect(() => {
    if (!notices.length) {
      pinned.current = false;
      setOpen(false);
    }
  }, [notices.length]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) {
        pinned.current = false;
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);

  if (!notices.length) return null;
  return (
    <div
      ref={root}
      className={styles.shelf}
      onMouseEnter={() => setOpen(true)}
      onMouseLeave={() => {
        if (!pinned.current && !root.current?.contains(document.activeElement))
          setOpen(false);
      }}
      onFocus={() => {
        if (skipFocus.current) skipFocus.current = false;
        else setOpen(true);
      }}
      onBlur={(event) => {
        if (
          !pinned.current &&
          !event.currentTarget.contains(event.relatedTarget)
        )
          setOpen(false);
      }}
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        pinned.current = false;
        setOpen(false);
        if (document.activeElement !== trigger.current) {
          skipFocus.current = true;
          trigger.current?.focus();
        }
      }}
    >
      <button
        ref={trigger}
        type="button"
        className={styles.trigger}
        aria-label={t("chat.pushToast.unread", { count })}
        aria-expanded={open}
        aria-controls="expert-notification-list"
        onClick={() => {
          pinned.current = !pinned.current;
          setOpen(pinned.current);
        }}
      >
        <Bell size={16} aria-hidden="true" />
        <span>{t("chat.pushToast.messages")}</span>
        <span className={styles.count} aria-hidden="true">
          {count > 99 ? "99+" : count}
        </span>
        <ChevronDown
          size={13}
          aria-hidden="true"
          className={open ? styles.chevronOpen : undefined}
        />
      </button>
      {open && (
        <section
          id="expert-notification-list"
          className={styles.panel}
          aria-label={t("chat.pushToast.messages")}
        >
          <div className={styles.heading}>
            <strong>{t("chat.pushToast.messages")}</strong>
            <button
              type="button"
              className={styles.clear}
              onClick={() => {
                pinned.current = false;
                setOpen(false);
                onClear();
              }}
            >
              <CheckCheck size={14} aria-hidden="true" />
              {t("chat.pushToast.clear")}
            </button>
          </div>
          <ul className={styles.list}>
            {notices.map((notice) => (
              <li
                key={notice.id}
                className={styles.row}
                style={
                  {
                    "--notice-accent": notice.color || "var(--fn-color-brand)",
                  } as CSSProperties
                }
              >
                <button
                  type="button"
                  className={styles.message}
                  onClick={() => {
                    pinned.current = false;
                    setOpen(false);
                    onOpen(notice);
                  }}
                >
                  <span className={styles.avatar}>
                    {notice.iconUrl || notice.iconName ? (
                      <ExpertIcon
                        iconUrl={notice.iconUrl}
                        iconName={notice.iconName}
                        size={22}
                      />
                    ) : (
                      <Bell size={18} aria-hidden="true" />
                    )}
                  </span>
                  <span className={styles.content}>
                    <span className={styles.identity}>
                      <strong>{notice.name}</strong>
                      {notice.count > 1 && (
                        <span className={styles.threadCount}>
                          {notice.count}
                        </span>
                      )}
                    </span>
                    <span className={styles.preview}>{notice.text}</span>
                  </span>
                </button>
                <button
                  type="button"
                  className={styles.dismiss}
                  aria-label={t("chat.pushToast.dismiss", {
                    name: notice.name,
                  })}
                  onClick={() => onDismiss(notice.id)}
                >
                  <X size={14} aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
          <div className={styles.footer}>
            {t("chat.pushToast.openConversation")}
          </div>
        </section>
      )}
    </div>
  );
}
