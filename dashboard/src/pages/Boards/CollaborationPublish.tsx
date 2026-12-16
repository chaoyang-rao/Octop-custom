import { Alert, Button, Checkbox, Input, Radio, Select } from "antd";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type {
  BoardTemplate,
  ShareInput,
  TemplateCard,
  TemplateLibrary,
} from "../../api/types/boardShares";
import { metricLabel } from "./model";
import { templateCards } from "./boardSharing";
import type { Board } from "./types";
import styles from "./Collaboration.module.less";

const labels = "boards.sharing.";

export function TemplateCards({
  cards,
  selection,
}: {
  cards: TemplateCard[];
  selection?: { skipped: Set<number>; change: (next: Set<number>) => void };
}) {
  const { t } = useTranslation();
  return (
    <ul className={styles.cards}>
      {cards.map((card, i) => {
        const title =
          card.title ||
          card.metrics.map(metricLabel).join(" / ") ||
          t("boards.page." + card.type);
        const content = (
          <>
            {title}
            <span className={styles.meta}>
              {t("boards.page." + card.type)} ·{" "}
              {t("boards.page.width" + card.width)}
              {card.recipe && " · MCP"}
            </span>
          </>
        );
        return (
          <li key={i}>
            {selection ? (
              <Checkbox
                checked={!selection.skipped.has(i)}
                onChange={({ target }) => {
                  const next = new Set(selection.skipped);
                  if (target.checked) next.delete(i);
                  else next.add(i);
                  selection.change(next);
                }}
              >
                {content}
              </Checkbox>
            ) : (
              content
            )}
          </li>
        );
      })}
    </ul>
  );
}

export default function CollaborationPublish({
  board,
  target,
  members,
  personal,
  busy,
  onBack,
  onPublish,
}: {
  board: Board;
  target?: BoardTemplate;
  members: TemplateLibrary["members"];
  busy: boolean;
  personal: boolean;
  onBack: () => void;
  onPublish: (input: ShareInput) => void;
}) {
  const { t } = useTranslation();
  const [name, setName] = useState(target?.name ?? board.name);
  const [ids, setIds] = useState(target?.member_ids ?? []);
  const [visibility, setVisibility] = useState<"all" | "selected" | "private">(
    target?.audience === "all" ? "all" : ids.length ? "selected" : "private",
  );
  const [skipped, setSkipped] = useState(new Set<number>());
  const cards = templateCards(board.cards);
  const included = cards.filter((_, i) => !skipped.has(i));
  const selected = visibility === "selected";
  return (
    <>
      <div>
        <strong>
          {t(labels + (target ? "replace" : "from"), {
            board: board.name,
            name: target?.name,
          })}
        </strong>
        <div className={styles.meta}>{t(labels + "review")}</div>
      </div>
      <label className={styles.field}>
        {t(labels + "name")}
        <Input
          maxLength={60}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <div className={styles.field}>
        <span>{t(labels + "visibility")}</span>
        <Radio.Group
          className={styles.actions}
          value={visibility}
          onChange={(e) => setVisibility(e.target.value)}
        >
          <Radio value="private">{t(labels + "private")}</Radio>
          {!personal && (
            <Radio value="selected" disabled={!members.length && !ids.length}>
              {t(labels + "selected")}
            </Radio>
          )}
          {!personal && <Radio value="all">{t(labels + "all")}</Radio>}
        </Radio.Group>
        {selected && (
          <Select
            mode="multiple"
            showSearch
            allowClear
            optionFilterProp="label"
            aria-label={t(labels + "members")}
            placeholder={t(labels + "members")}
            value={ids}
            onChange={setIds}
            options={members.map((item) => ({
              label: item.name,
              value: item.id,
            }))}
          />
        )}
        {visibility === "all" && (
          <div className={styles.meta}>{t(labels + "allHint")}</div>
        )}
      </div>
      <div className={styles.field}>
        <strong>{t(labels + "included", { count: included.length })}</strong>
        <div className={styles.meta}>{t(labels + "exclusions")}</div>
        {cards.length ? (
          <TemplateCards
            cards={cards}
            selection={{ skipped, change: setSkipped }}
          />
        ) : (
          <Alert type="warning" showIcon message={t(labels + "noCards")} />
        )}
      </div>
      <div className={styles.footer}>
        <Button disabled={busy} onClick={onBack}>
          {t("boards.page.cancel")}
        </Button>
        <Button
          type="primary"
          loading={busy}
          disabled={
            !included.length || !name.trim() || (selected && !ids.length)
          }
          onClick={() =>
            onPublish({
              name: name.trim(),
              refreshMinutes: board.refreshMinutes,
              cards: included,
              audience: visibility === "all" ? "all" : "selected",
              member_ids: selected ? ids : [],
            })
          }
        >
          {t(labels + (target ? "confirmUpdate" : "confirmPublish"))}
        </Button>
      </div>
    </>
  );
}
