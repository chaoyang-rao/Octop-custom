import { useCallback, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { Check, Import, Info } from "../../../components/arcIcons";
import cx from "classnames";
import SearchablePickerPanel, {
  pickerStyles,
} from "../../../components/ChatPicker/SearchablePickerPanel";
import { message } from "@/utils/antdMessage";
import type { SkillSpec } from "../../Agent/Skills/useSkills";
import { useSkillDisplayName } from "../../Agent/Skills/skillDisplayNames";
import styles from "../index.module.less";

interface SkillPickerPopoverProps {
  skills: SkillSpec[];
  /** Skill ``/slug`` tokens currently in the composer. */
  activeSlugs?: readonly string[] | null;
  onSelectSkill: (slug: string) => void;
  onNavigateAway?: () => void;
  /** Bridge shadow session — manage actions live on the peer. */
  remoteManaged?: boolean;
}

/** User-installed skills first; built-in skills last. */
function skillPickerKindRank(kind: SkillSpec["kind"]): number {
  switch (kind) {
    case "workspace":
      return 0;
    case "package":
      return 1;
    case "builtin":
      return 2;
  }
}

export default function SkillPickerPopover({
  skills,
  activeSlugs = null,
  onSelectSkill,
  onNavigateAway,
  remoteManaged = false,
}: SkillPickerPopoverProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const skillDisplayName = useSkillDisplayName();
  const activeSet = useMemo(() => {
    const set = new Set<string>();
    for (const slug of activeSlugs ?? []) {
      const normalized = slug.trim().toLowerCase();
      if (normalized) set.add(normalized);
    }
    return set;
  }, [activeSlugs]);

  const enabledSkills = useMemo(
    () =>
      skills
        .filter((skill) => skill.enabled)
        .sort(
          (a, b) => skillPickerKindRank(a.kind) - skillPickerKindRank(b.kind),
        ),
    [skills],
  );

  const filterFn = useCallback(
    (skill: SkillSpec, query: string) => {
      const label = skillDisplayName(skill);
      const q = query.toLowerCase();
      return (
        label.toLowerCase().includes(q) ||
        skill.name.toLowerCase().includes(q) ||
        skill.slug.toLowerCase().includes(q) ||
        (skill.description || "").toLowerCase().includes(q)
      );
    },
    [skillDisplayName],
  );

  return (
    <SearchablePickerPanel
      items={enabledSkills}
      filterFn={filterFn}
      searchPlaceholder={t("chat.skillPickerSearch", "Search skills")}
      emptyMessage={t("chat.skillPickerEmpty")}
      width="wide"
      footerIcon={
        remoteManaged ? (
          <Info size={15} aria-hidden />
        ) : (
          <Import size={15} aria-hidden />
        )
      }
      footerLabel={
        remoteManaged
          ? t("chat.remoteExpert.manageOnPeer")
          : t("skills.importSkills")
      }
      footerMuted={remoteManaged}
      onFooterClick={() => {
        if (remoteManaged) {
          message.info(t("chat.remoteExpert.manageToast"));
          return;
        }
        onNavigateAway?.();
        navigate("/personalization/skills");
      }}
      renderItem={(skill) => {
        const label = skillDisplayName(skill);
        const active = activeSet.has(skill.slug.toLowerCase());
        return (
          <button
            key={skill.slug}
            type="button"
            className={cx(
              styles.skillPickerItem,
              active && styles.skillPickerItemActive,
            )}
            aria-pressed={active}
            onClick={() => {
              onSelectSkill(skill.slug);
              onNavigateAway?.();
            }}
          >
            <span className={pickerStyles.itemText}>
              <span className={pickerStyles.itemName}>{label}</span>
              {skill.description ? (
                <span className={pickerStyles.itemDesc}>
                  {skill.description}
                </span>
              ) : null}
            </span>
            {active ? (
              <Check
                size={16}
                className={styles.skillPickerCheck}
                aria-hidden
              />
            ) : null}
          </button>
        );
      }}
    />
  );
}
