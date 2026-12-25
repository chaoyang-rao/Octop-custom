import { Button, Modal, Space, Typography } from "antd";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { boardReports, type Receipt } from "../../api/modules/boardReports";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import { parseApiError } from "../../utils/apiError";

export default function ReportToSelf({ text }: { text: string }) {
  const user = useCurrentUser();
  if (!user) return null;
  return <Report key={user.id} owner={user.id} text={text} />;
}

function Report({ text, owner }: { text: string; owner: number }) {
  const { t } = useTranslation();
  const tz = useServerTimezone();
  const [preview, setPreview] = useState("");
  const [receipt, setReceipt] = useState<Receipt>();
  const [history, setHistory] = useState<Receipt[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [left, setLeft] = useState(30);
  const pending = useRef("");
  const mounted = useRef(true);
  const sending = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      const id = pending.current;
      pending.current = "";
      if (id) void boardReports.finish(id, false).catch(() => {});
    };
  }, []);
  async function begin() {
    if (sending.current || pending.current) return;
    sending.current = true;
    setBusy(true);
    setError("");
    try {
      const item = await boardReports.prepare(owner, preview);
      if (!mounted.current) {
        void boardReports.finish(item.ticket, false).catch(() => {});
        return;
      }
      pending.current = item.ticket;
      setLeft(30);
      setReceipt(item);
    } catch (e) {
      setError(parseApiError(e)?.message ?? t("boards.report.unknown"));
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }
  async function finish(send: boolean) {
    const id = pending.current;
    if (!id || sending.current || !mounted.current) return;
    pending.current = "";
    sending.current = true;
    setBusy(true);
    try {
      const item = await boardReports.finish(id, send);
      setReceipt(item);
      setHistory((old) => [item, ...old].slice(0, 10));
    } catch {
      setReceipt(undefined);
      setError(t("boards.report.unknown"));
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }
  useEffect(() => {
    if (receipt?.status !== "pending") return;
    const deadline = Date.now() + 30000;
    const timer = window.setInterval(() => {
      const ms = deadline - Date.now();
      setLeft(Math.max(0, Math.ceil(ms / 1000)));
      if (ms <= 0) {
        clearInterval(timer);
        void finish(ms > -3000 && document.visibilityState === "visible");
      }
    }, 250);
    return () => clearInterval(timer);
  }, [receipt]);
  const locked = receipt?.status === "pending";
  return (
    <>
      <Button
        type="link"
        size="small"
        onClick={() => {
          setPreview(text);
          setReceipt(undefined);
          setError("");
          setHistory([]);
          void boardReports
            .history()
            .then(setHistory)
            .catch(() => {});
        }}
      >
        {t("boards.report.title")}
      </Button>
      <Modal
        title={t("boards.report.title")}
        open={!!preview}
        closable={!busy && !locked}
        maskClosable={false}
        keyboard={!busy && !locked}
        onCancel={() => setPreview("")}
        footer={null}
      >
        <p>{t("boards.report.note")}</p>
        <Typography.Paragraph
          style={{
            maxHeight: 240,
            overflow: "auto",
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
          }}
        >
          {preview}
        </Typography.Paragraph>
        {error && <p role="alert">{error}</p>}
        {preview.length > 5000 && <p role="alert">{t("boards.report.long")}</p>}
        {locked ? (
          <Space wrap>
            <span role="status">
              {t("boards.report.delay", { count: left })}
            </span>
            <Button
              type="primary"
              disabled={busy}
              onClick={() => void finish(false)}
            >
              {t("boards.report.cancel")}
            </Button>
            <Button disabled={busy} onClick={() => void finish(true)}>
              {t("boards.report.now")}
            </Button>
          </Space>
        ) : receipt ? (
          <p role="status">{t("boards.report." + receipt.status)}</p>
        ) : (
          <Button
            type="primary"
            disabled={preview.length > 5000 || !!error}
            loading={busy}
            onClick={() => void begin()}
          >
            {t("boards.report.confirm")}
          </Button>
        )}
        {history.length > 0 && (
          <details style={{ marginTop: 16 }}>
            <summary>{t("boards.report.history")}</summary>
            {history.map((h) => (
              <p key={h.ticket}>
                {formatServerIsoDateTime(
                  new Date(h.at * 1000).toISOString(),
                  tz,
                )}{" "}
                · {t("boards.report." + h.status)} · {h.ticket.slice(0, 8)}
              </p>
            ))}
          </details>
        )}
      </Modal>
    </>
  );
}
