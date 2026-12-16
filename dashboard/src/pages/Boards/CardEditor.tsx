import { Button, Form, Input, Modal, Segmented, Select } from "antd";
import { Database } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { metricLabel, newId, sourceLabel } from "./model";
import { metricSources, type BoardCard, type MetricId } from "./types";

const labels = "boards.page.";

export default function CardEditor({
  card,
  onSave,
  onCancel,
  onCustom,
}: {
  card?: BoardCard;
  onSave: (card: BoardCard) => void;
  onCancel: () => void;
  onCustom: () => void;
}) {
  const { t } = useTranslation();
  const [type, setType] = useState<BoardCard["type"]>(card?.type ?? "kpi");
  const [title, setTitle] = useState(card?.title ?? "");
  const [note, setNote] = useState(card?.note ?? "");
  const [width, setWidth] = useState(card?.width ?? 1);
  const [ids, setIds] = useState<MetricId[]>(card?.metrics ?? []);
  const groups = [...new Set(Object.values(metricSources))].map((source) => ({
    label: sourceLabel(source),
    options: (Object.keys(metricSources) as MetricId[])
      .filter((id) => metricSources[id] === source)
      .map((id) => ({ label: metricLabel(id), value: id })),
  }));
  const save = () => {
    const next: BoardCard = {
      id: card?.id ?? newId(),
      type,
      width,
      metrics: type === "note" ? [] : type === "kpi" ? ids.slice(0, 1) : ids,
    };
    if (card?.recipe) next.recipe = card.recipe;
    if (card?.height != null) next.height = card.height;
    if (title.trim()) next.title = title.trim();
    if (type === "note") next.note = note.trim();
    onSave(next);
  };

  return (
    <Modal
      open
      onCancel={onCancel}
      focusTriggerAfterClose={false}
      title={t(labels + (card ? "editCard" : "addCard"))}
      onOk={save}
      okText={t(labels + "save")}
      cancelText={t(labels + "cancel")}
      okButtonProps={{
        disabled: card?.recipe
          ? !title.trim()
          : type === "note"
          ? !note.trim()
          : !ids.length,
      }}
    >
      <Form layout="vertical">
        {!card && (
          <Form.Item extra={t("boards.dynamic.manualHint")}>
            <Button icon={<Database size={15} />} onClick={onCustom}>
              {t("boards.dynamic.custom")}
            </Button>
          </Form.Item>
        )}
        <Form.Item label={t(labels + "type")}>
          <Segmented
            block
            size="small"
            value={type}
            options={(["kpi", "bar", "line", "table", "note"] as const)
              .filter((key) => !card?.recipe || key !== "note")
              .map((value) => ({ label: t(labels + value), value }))}
            onChange={(value) => {
              setType(value);
              if (!card) setWidth(value === "kpi" ? 1 : 2);
            }}
          />
        </Form.Item>
        {card?.recipe ? null : type === "note" ? (
          <Form.Item label={t(labels + "noteText")} htmlFor="board-note">
            <Input.TextArea
              id="board-note"
              maxLength={4000}
              showCount
              autoSize={{ minRows: 4, maxRows: 10 }}
              value={note}
              onChange={(event) => setNote(event.target.value)}
            />
          </Form.Item>
        ) : (
          <Form.Item label={t(labels + "metric")} htmlFor="board-metrics">
            <Select<MetricId | MetricId[]>
              id="board-metrics"
              key={type}
              mode={type === "kpi" ? undefined : "multiple"}
              showSearch
              optionFilterProp="label"
              placeholder={t(labels + "select")}
              options={groups}
              value={type === "kpi" ? ids[0] : ids}
              onChange={(value) =>
                setIds(Array.isArray(value) ? value : [value])
              }
            />
          </Form.Item>
        )}
        <Form.Item label={t(labels + "cardTitle")} htmlFor="board-title">
          <Input
            id="board-title"
            value={title}
            maxLength={60}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={t(labels + "labelHint")}
          />
        </Form.Item>
        <Form.Item label={t(labels + "width")}>
          <Segmented
            block
            value={width}
            onChange={setWidth}
            options={([1, 2, 3] as const).map((value) => ({
              label: t(labels + "width" + value),
              value,
            }))}
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}
