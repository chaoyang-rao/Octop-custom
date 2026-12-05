import { useState } from "react";
import { Alert, Button, Modal, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import { meetingKnowledgeApi } from "../../api/modules/meetingKnowledge";
import { apiErrorMessage } from "../../utils/apiError";
import { saveBlobAsFile } from "../../utils/saveBlobAsFile";

export default function MeetingVaultAccess() {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const run = async (op: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await op();
    } catch (cause) {
      setError(apiErrorMessage(cause, t("meetingKnowledge.failed"), t));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <Button onClick={() => setOpen(true)}>
        {t("meetingKnowledge.obsidian")}
      </Button>
      <Modal
        open={open}
        title={t("meetingKnowledge.obsidian")}
        onCancel={() => {
          setOpen(false);
          setToken("");
        }}
        footer={null}
      >
        <Space direction="vertical" style={{ width: "100%" }} size="middle">
          <Typography.Paragraph>
            {t("meetingKnowledge.obsidianHint")}
          </Typography.Paragraph>
          {error && <Alert type="error" message={error} />}
          <Button
            disabled={busy}
            onClick={() =>
              void run(async () => {
                saveBlobAsFile(
                  await meetingKnowledgeApi.plugin(),
                  "octop-meeting-vault.zip",
                );
              })
            }
          >
            {t("meetingKnowledge.plugin")}
          </Button>
          <Button
            loading={busy}
            onClick={() =>
              void run(async () => {
                if (token) await meetingKnowledgeApi.revokeToken(token);
                setToken((await meetingKnowledgeApi.issueToken()).token);
              })
            }
          >
            {t("meetingKnowledge.createToken")}
          </Button>
          {token && (
            <>
              <Alert type="info" message={t("meetingKnowledge.tokenHint")} />
              <Typography.Text copyable={{ text: token }}>
                {token}
              </Typography.Text>
              <Button
                disabled={busy}
                onClick={() =>
                  void run(async () => {
                    await meetingKnowledgeApi.revokeToken(token);
                    setToken("");
                  })
                }
              >
                {t("meetingKnowledge.revokeToken")}
              </Button>
            </>
          )}
        </Space>
      </Modal>
    </>
  );
}
