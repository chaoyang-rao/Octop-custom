import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import { requestBlob } from "../../../api/request";
import { getDocKind } from "../../../utils/docKind";
import { workspaceDownloadUrl } from "../../../utils/toolMediaBlocks";
import { isProbablyText } from "../../Agent/Workspace/utils/fileKind";
import { getPreviewKind } from "../../Agent/Workspace/components/FilePreview";
import styles from "../index.module.less";

const DocumentPreviewCore = lazy(
  () => import("../../../components/DocumentPreviewCore"),
);
const MAX_INLINE_TEXT_BYTES = 256 * 1024;
const MAX_INLINE_HTML_BYTES = 4 * 1024 * 1024;
const STATIC_HTML_POLICY = `<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; media-src data:; base-uri 'none'; form-action 'none'">`;

export function getInlineFileKind(filename: string) {
  const doc = getDocKind(filename);
  if (doc && doc !== "doc" && doc !== "ppt") return doc;

  const previewKind = getPreviewKind(filename);
  if (previewKind === "html") return "html";
  if (previewKind === "markdown" || isProbablyText(filename)) return "text";
  return null;
}

type InlineFileKind = NonNullable<ReturnType<typeof getInlineFileKind>>;

function TextFilePreview({
  apiPath,
  filename,
  html,
}: {
  apiPath: string;
  filename: string;
  html: boolean;
}) {
  const { t } = useTranslation();
  const [result, setResult] = useState<{
    content?: string;
    error?: boolean;
    truncated?: boolean;
  } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const load = async () => {
      try {
        const blob = await requestBlob(apiPath, { signal: controller.signal });
        const renderHtml = html && blob.size <= MAX_INLINE_HTML_BYTES;
        const file = renderHtml ? blob : blob.slice(0, MAX_INLINE_TEXT_BYTES);
        const content = await file.text();
        const truncated = file.size < blob.size;
        if (!controller.signal.aborted) setResult({ content, truncated });
      } catch {
        if (!controller.signal.aborted) setResult({ error: true });
      }
    };
    void load();
    return () => controller.abort();
  }, [apiPath, html]);

  if (!result) return <span role="status">{t("common.loading")}</span>;
  if (result.error) {
    return <span role="status">{t("workspace.mediaLoadFailed")}</span>;
  }
  if (!result.content) return <span>{t("workspace.emptyFile")}</span>;
  if (html && !result.truncated) {
    return (
      <iframe
        className={styles.inlineFileHtml}
        title={filename}
        sandbox=""
        srcDoc={STATIC_HTML_POLICY + result.content}
      />
    );
  }
  return (
    <pre className={styles.inlineFileText} tabIndex={0} aria-label={filename}>
      {result.content}
      {result.truncated ? "\n…" : ""}
    </pre>
  );
}

export function ChatFileInlinePreview({
  agentId,
  path,
  filename,
  kind,
}: {
  agentId: string;
  path: string;
  filename: string;
  kind: InlineFileKind;
}) {
  const { t } = useTranslation();
  const frameRef = useRef<HTMLDivElement>(null);
  const [nearViewport, setNearViewport] = useState(false);
  const apiPath = workspaceDownloadUrl(agentId, path).replace(/^\/api/, "");
  const fetchBlob = useCallback(
    (
      onProgress?: (loaded: number, total: number) => void,
      signal?: AbortSignal,
    ) => requestBlob(apiPath, { signal }, onProgress),
    [apiPath],
  );

  useEffect(() => {
    if (!frameRef.current) return;
    if (typeof IntersectionObserver === "undefined") {
      setNearViewport(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setNearViewport(true);
          observer.disconnect();
        }
      },
      { rootMargin: "160px" },
    );
    observer.observe(frameRef.current);
    return () => observer.disconnect();
  }, []);

  return (
    <div className={styles.inlineFilePreview} ref={frameRef}>
      {nearViewport &&
        (kind === "html" || kind === "text" ? (
          <TextFilePreview
            key={apiPath}
            apiPath={apiPath}
            filename={filename}
            html={kind === "html"}
          />
        ) : (
          <Suspense fallback={<span role="status">{t("common.loading")}</span>}>
            <DocumentPreviewCore
              kind={kind}
              filename={filename}
              fetchBlob={fetchBlob}
            />
          </Suspense>
        ))}
    </div>
  );
}
