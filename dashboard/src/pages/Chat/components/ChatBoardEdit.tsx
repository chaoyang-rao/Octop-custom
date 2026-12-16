import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Flex, Modal, Select, Typography } from "antd";
import { useTranslation } from "react-i18next";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import BoardEditDialog from "../../Boards/BoardEditDialog";
import MonitorConversation from "../../Boards/MonitorConversation";
import { useBoards } from "../../Boards/model";
import { boardTarget, wantsBoardMonitor } from "../utils/boardEdit";

export default function ChatBoardEdit({
  prompt,
  onClose,
}: {
  prompt: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const monitoring = wantsBoardMonitor(prompt);
  const [state] = useBoards();
  const [target, setTarget] = useState(() => boardTarget(prompt, state));
  const [choice, setChoice] = useState<string>();
  const navigate = useNavigate();
  const selected = state.boards.find((board) => board.id === target);
  const pageId = selected?.page && !monitoring ? selected.id : undefined;
  useEffect(() => {
    if (!pageId) return;
    onClose();
    navigate("/boards", {
      state: { pageRequest: { targetId: pageId, editing: true, prompt } },
    });
  }, [navigate, onClose, pageId, prompt]);
  if (pageId) return null;
  if (monitoring && !userCan(user, "connector_enabled"))
    return (
      <Modal
        open
        title={t("common.noPermission")}
        onCancel={onClose}
        footer={null}
      >
        {t("common.noPermissionHint")}
      </Modal>
    );
  if (selected && monitoring)
    return (
      <MonitorConversation
        board={selected}
        initialPrompt={prompt}
        onClose={onClose}
      />
    );
  if (selected) {
    return (
      <BoardEditDialog
        initialBoardId={target}
        initialPrompt={prompt || undefined}
        onClose={onClose}
      />
    );
  }
  return (
    <Modal
      open
      title={t("boardChat.chooseEditTarget")}
      onCancel={onClose}
      onOk={() => setTarget(choice)}
      okButtonProps={{
        disabled: !state.boards.some((board) => board.id === choice),
      }}
      okText={t(prompt ? "boardChat.previewEdit" : "boardChat.continueEdit")}
      cancelText={t("common.cancel")}
    >
      <Flex vertical gap={12}>
        {prompt && (
          <Typography.Text ellipsis={{ tooltip: prompt }}>
            {prompt}
          </Typography.Text>
        )}
        <Typography.Text type="secondary">
          {t(prompt ? "boardChat.confirmTarget" : "boardChat.editHint")}
        </Typography.Text>
        <Select
          aria-label={t("boardChat.chooseEditTarget")}
          placeholder={t("boardChat.target")}
          showSearch
          optionFilterProp="label"
          value={choice}
          onChange={setChoice}
          options={state.boards.map((board) => ({
            value: board.id,
            label: board.name,
          }))}
        />
      </Flex>
    </Modal>
  );
}
