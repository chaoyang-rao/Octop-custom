import { useState } from "react";
import {
  App,
  Button,
  Checkbox,
  Flex,
  Input,
  Modal,
  Segmented,
  Select,
  Typography,
} from "antd";
import { useTranslation } from "react-i18next";
import { useNavigate, useParams } from "react-router-dom";
import {
  cardsFor,
  metricLabel,
  newId,
  parseMetrics,
  sourceLabel,
  useBoards,
} from "../../Boards/model";
import {
  metricSources,
  type BoardCard,
  type MetricId,
  type SourceId,
} from "../../Boards/types";
import { getSnapshot } from "../hooks/chatStore";

const sources = [...new Set(Object.values(metricSources))];
const ids = Object.keys(metricSources) as MetricId[];

function precedingQuestion(threadId: string | undefined, messageId: string) {
  if (!threadId) return "";
  const { messages } = getSnapshot(threadId);
  const index = messages.findIndex((item) => item.id === messageId);
  for (let i = index - 1; i >= 0; i--) {
    if (messages[i].role === "user") return messages[i].content;
  }
  return "";
}

export default function PinBoardDialog({
  messageId,
  answer,
  onClose,
}: {
  messageId: string;
  answer: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const navigate = useNavigate();
  const { threadId } = useParams();
  const [state, save] = useBoards();
  const cardBoards = state.boards.filter((item) => !item.page);
  const [target, setTarget] = useState(
    cardBoards.some((item) => item.id === state.activeId) ? state.activeId : "",
  );
  const [name, setName] = useState("");
  const [question] = useState(() =>
    precedingQuestion(threadId, messageId).trim(),
  );
  const [selected, setSelected] = useState(() =>
    parseMetrics(`${question}\n${answer}`),
  );
  const [mode, setMode] = useState(selected.length ? "live" : "note");
  const [view, setView] = useState<"kpi" | "bar" | "line" | "table">("kpi");
  const [note, setNote] = useState(answer.trim());
  const board = cardBoards.find((item) => item.id === target);
  const duplicate =
    !target && state.boards.some((item) => item.name === name.trim());
  const valid =
    (target ? !!board : !!name.trim() && !duplicate) &&
    (mode === "live"
      ? !!selected.length
      : !!note.trim() && note.length <= 4000);

  function pin(open: boolean) {
    if (!valid) return;
    const cards: BoardCard[] =
      mode === "live"
        ? cardsFor(selected, view)
        : [
            {
              id: newId(),
              type: "note",
              title: t("boardChat.noteTitle"),
              note: note.trim(),
              metrics: [],
              width: 2,
            },
          ];
    const active = board
      ? { ...board, cards: [...board.cards, ...cards] }
      : { id: newId(), name: name.trim(), cards, refreshMinutes: 15 };
    const saved = save({
      activeId: active.id,
      boards: board
        ? state.boards.map((item) => (item.id === board.id ? active : item))
        : [...state.boards, active],
    });
    if (!saved) return;
    message.success(t("boardChat.saved", { name: active.name }));
    onClose();
    if (open) navigate("/boards");
  }

  return (
    <Modal
      open
      title={t("boardChat.pin")}
      onCancel={onClose}
      width={510}
      footer={
        <Flex justify="end" wrap gap={8}>
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          <Button disabled={!valid} onClick={() => pin(false)}>
            {t("boardChat.save")}
          </Button>
          <Button type="primary" disabled={!valid} onClick={() => pin(true)}>
            {t("boardChat.open")}
          </Button>
        </Flex>
      }
    >
      <Flex vertical gap={12}>
        <Flex vertical gap={4}>
          <Button
            block
            onClick={() => {
              onClose();
              navigate("/boards", {
                state: { boardPrompt: question.slice(0, 1200) },
              });
            }}
          >
            {t("boardChat.custom")}
          </Button>
          <Typography.Text type="secondary">
            {t("boardChat.customHint")}
          </Typography.Text>
        </Flex>
        {!cardBoards.some((item) => item.id === state.activeId) && (
          <Typography.Text type="secondary">
            {t("boards.studio.chooseCards")}
          </Typography.Text>
        )}
        <Select
          aria-label={t("boardChat.target")}
          value={target}
          onChange={setTarget}
          options={[
            ...cardBoards.map((item) => ({
              label: item.name,
              value: item.id,
            })),
            { label: t("boardChat.new"), value: "" },
          ]}
        />
        {!target && (
          <>
            <Input
              aria-label={t("boardChat.name")}
              placeholder={t("boardChat.name")}
              maxLength={60}
              value={name}
              onChange={(e) => setName(e.target.value)}
              status={duplicate ? "error" : undefined}
            />
            {duplicate && (
              <Typography.Text type="danger">
                {t("boardChat.duplicate")}
              </Typography.Text>
            )}
          </>
        )}
        <Segmented
          block
          value={mode}
          onChange={setMode}
          options={[
            { value: "live", label: t("boardChat.live") },
            { value: "note", label: t("boardChat.note") },
          ]}
        />
        {mode === "live" ? (
          <>
            <Typography.Text type="secondary">
              {t("boardChat.scope")}
            </Typography.Text>
            {sources.map((source: SourceId) => (
              <Flex vertical key={source} gap={4}>
                <Typography.Text strong>{sourceLabel(source)}</Typography.Text>
                <Flex wrap gap={8}>
                  {ids
                    .filter((id) => metricSources[id] === source)
                    .map((id) => (
                      <Checkbox
                        key={id}
                        checked={selected.includes(id)}
                        onChange={(e) =>
                          setSelected(
                            e.target.checked
                              ? [...selected, id]
                              : selected.filter((item) => item !== id),
                          )
                        }
                      >
                        {metricLabel(id)}
                      </Checkbox>
                    ))}
                </Flex>
              </Flex>
            ))}
            <Segmented
              block
              value={view}
              onChange={setView}
              options={(["kpi", "bar", "line", "table"] as const).map(
                (value) => ({
                  value,
                  label: t(`boardChat.${value}`),
                }),
              )}
            />
          </>
        ) : (
          <>
            <Typography.Text type="secondary">
              {t("boardChat.noteHint")}
            </Typography.Text>
            <Input.TextArea
              aria-label={t("boardChat.noteBody")}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              status={note.length > 4000 ? "error" : undefined}
              autoSize={{ minRows: 4, maxRows: 10 }}
            />
            {note.length > 4000 && (
              <Typography.Text type="danger">
                {t("boardChat.tooLong")}
              </Typography.Text>
            )}
          </>
        )}
      </Flex>
    </Modal>
  );
}
