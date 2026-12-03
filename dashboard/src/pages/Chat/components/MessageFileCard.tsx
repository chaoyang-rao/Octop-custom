import { useCallback, useState } from "react";
import { Download, Eye, Paperclip, X } from "../../../components/arcIcons";
import { useTranslation } from "react-i18next";
import { downloadAuthFile } from "../../../components/AuthFileDownloadLink";
import { saveBlobAsFile } from "../../../utils/saveBlobAsFile";
import { isDesktopShell } from "../../../utils/desktopChrome";
import {
  isDataUrl,
  needsAuthBlobFetch,
  workspaceDownloadUrl,
  workspacePathForInlinePreview,
  workspacePathFromAccessUrl,
} from "../../../utils/toolMediaBlocks";
import { getDocKind } from "../../Agent/Workspace/utils/docKind";
import { getMediaKind } from "../../Agent/Workspace/utils/mediaKind";
import { isProbablyText } from "../../Agent/Workspace/utils/fileKind";
import { useChatFilePreview } from "../ChatFilePreviewContext";
import {
  ChatFileInlinePreview,
  getInlineFileKind,
} from "./ChatFileInlinePreview";
import styles from "../index.module.less";

import { message as antMessage } from "@/utils/antdMessage";

/** Files the browser can render inline (vs. pure binary blobs). */
function isPreviewable(name: string): boolean {
  return (
    isProbablyText(name) ||
    getMediaKind(name) !== null ||
    getDocKind(name) !== null
  );
}

/** Authenticated download card for chat / tool-result non-image files. */
export function MessageFileCard({
  url,
  filename,
  agentId,
  workspacePath,
  onRemove,
}: {
  url: string;
  filename?: string;
  agentId?: string | null;
  workspacePath?: string;
  onRemove?: () => void;
}) {
  const { t } = useTranslation();
  const filePreview = useChatFilePreview();
  const [loading, setLoading] = useState(false);
  const resolvedPath = workspacePath || workspacePathFromAccessUrl(url) || "";
  const downloadUrl =
    (!url || url.startsWith("workspace://")) && resolvedPath && agentId
      ? workspaceDownloadUrl(agentId, resolvedPath)
      : url;
  const needsAuth = needsAuthBlobFetch(downloadUrl) || isDataUrl(downloadUrl);
  const label = filename || resolvedPath.split(/[\\/]/).pop() || url;
  const previewable = Boolean(
    resolvedPath && agentId && isPreviewable(label) && filePreview,
  );
  const inlinePath = workspacePathForInlinePreview(
    workspacePath || (needsAuth && url.startsWith("/api/") ? resolvedPath : ""),
    agentId,
  );
  const inlineKind = inlinePath && getInlineFileKind(label);

  const handleDownload = useCallback(async () => {
    if (!needsAuth) {
      if (isDesktopShell()) {
        setLoading(true);
        try {
          const res = await fetch(downloadUrl);
          if (!res.ok) throw new Error("download failed");
          const blob = await res.blob();
          await saveBlobAsFile(blob, filename || "download");
        } catch {
          antMessage.error(t("chat.downloadFailed", "下载失败，请重试"));
        } finally {
          setLoading(false);
        }
        return;
      }
      const a = document.createElement("a");
      a.href = downloadUrl;
      a.download = filename || "download";
      a.target = "_blank";
      a.rel = "noreferrer";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      return;
    }
    setLoading(true);
    try {
      await downloadAuthFile(downloadUrl, { filename });
    } catch {
      antMessage.error(t("chat.downloadFailed", "下载失败，请重试"));
    } finally {
      setLoading(false);
    }
  }, [downloadUrl, filename, needsAuth, t]);

  const openPreview = useCallback(() => {
    if (previewable && resolvedPath && filePreview) {
      filePreview.openFilePreview(resolvedPath, agentId);
    }
  }, [previewable, resolvedPath, filePreview, agentId]);

  const fileCard = (
    <div className={styles.messageFileCard}>
      <div className={styles.messageFileMeta}>
        <Paperclip
          size={16}
          strokeWidth={2}
          className={styles.messageFileIcon}
          aria-hidden
        />
        <span className={styles.messageFileName} title={label}>
          {label}
        </span>
      </div>
      {previewable && (
        <button
          type="button"
          className={styles.messageFileActionBtn}
          onClick={openPreview}
          title={t("chat.previewInSidebar")}
          aria-label={t("chat.previewInSidebar")}
        >
          <Eye size={15} strokeWidth={2} />
        </button>
      )}
      {downloadUrl && (
        <button
          type="button"
          className={styles.messageFileActionBtn}
          onClick={(e) => {
            e.stopPropagation();
            void handleDownload();
          }}
          disabled={loading}
          title={t("common.download")}
          aria-label={t("common.download")}
        >
          <Download size={15} strokeWidth={2} />
        </button>
      )}
      {onRemove && (
        <button
          type="button"
          className={styles.messageFileActionBtn}
          onClick={onRemove}
          aria-label={t("chat.removeAttachment")}
        >
          <X size={15} strokeWidth={2} />
        </button>
      )}
    </div>
  );

  if (!inlinePath || !inlineKind || !agentId) return fileCard;
  return (
    <div
      className={
        onRemove ? styles.composerInlineFile : styles.messageInlineFile
      }
    >
      {fileCard}
      <ChatFileInlinePreview
        agentId={agentId}
        path={inlinePath}
        filename={label}
        kind={inlineKind}
      />
    </div>
  );
}
