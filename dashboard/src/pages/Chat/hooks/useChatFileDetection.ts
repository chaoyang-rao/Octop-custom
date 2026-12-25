import { useCallback, useEffect, useState } from "react";
import {
  collectToolMediaFromToolData,
  workspacePathForInlinePreview,
  workspacePathFromAccessUrl,
} from "../../../utils/toolMediaBlocks";
import { getDocKind } from "../../../utils/docKind";
import { isProbablyText } from "../../Agent/Workspace/utils/fileKind";
import { getMediaKind } from "../../Agent/Workspace/utils/mediaKind";
import { isWriteToolName } from "../constants";
import {
  canonicalizeDockFilePath,
  dedupeDockFileRefs,
  type DockFileRef,
  normalizeDockFilePath,
} from "../utils/dockFilePath";
import type { ChatMessage } from "./useChat";

/**
 * Candidate JSON keys that may carry a workspace file path.
 * Harness tool schemas differ across versions, so we accept several names.
 */
const PATH_KEYS = [
  "path",
  "file_path",
  "filepath",
  "filename",
  "dest",
  "target_path",
  "output_path",
  "source",
] as const;

/** A conservative file-name suffix used as a last-resort path fallback. */
const PATH_EXT_RE = /\.[A-Za-z][A-Za-z0-9._+-]{0,11}$/;

function pickPathFromObject(parsed: Record<string, unknown>): string {
  for (const key of PATH_KEYS) {
    const value = parsed[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

/** Reject version tokens (``1.0.2``) and built-in skill docs from the list. */
function isDockListablePath(path: string): boolean {
  const posix = path.replace(/\\/g, "/");
  if (!posix) return false;
  if (/(^|\/)_builtin_skills(\/|$)/i.test(posix)) return false;
  const base = posix.split("/").filter(Boolean).pop() || posix;
  if (/^[\d.]+$/.test(base)) return false;
  if (!PATH_EXT_RE.test(base)) return false;
  return true;
}

/**
 * Read a path-like key from tool arguments (object or JSON string).
 * Does not scan free text — that is a last-resort fallback.
 */
function pathFromStructuredArgs(raw: unknown): string {
  if (raw === null || raw === undefined) return "";
  if (typeof raw === "object") {
    return pickPathFromObject(raw as Record<string, unknown>);
  }
  if (typeof raw === "string") {
    const s = raw.trim();
    if (!s) return "";
    try {
      const parsed = JSON.parse(s) as Record<string, unknown>;
      if (parsed && typeof parsed === "object") {
        return pickPathFromObject(parsed);
      }
    } catch {
      return "";
    }
  }
  return "";
}

/**
 * Scan free text (tool ``output``, non-JSON arguments) for a path. Prefers
 * the on-disk workspace absolute path the harness reports, then any
 * file-name-ish token.
 */
function pathFromText(text: string): string {
  if (!text) return "";
  // Prefer full absolute path ending at ``/.octop/agents/…`` (keep ``/home/…``).
  const absMatch = text.match(/(?:\/[\w.-]+)*\/\.octop\/agents\/[^\s"'<>]+/i);
  if (absMatch) return absMatch[0];
  const outbound = text.match(
    /(?:^|[\s"'`])((?:outbound|inbound)\/[^\s"'<>]+)/i,
  );
  if (outbound) return outbound[1];
  const relMatch = text.match(
    /(?:^|\s)((?:generated|outbound|inbound)\/[^\s"'<>]+)/i,
  );
  if (relMatch) return relMatch[1];
  const fileMatch = text.match(
    /(?:^|\s)([^\s"'<>]+\/[^\s"'<>]+\.[A-Za-z][A-Za-z0-9._+-]{0,11})(?=\s|$)/,
  );
  if (fileMatch && isDockListablePath(fileMatch[1])) return fileMatch[1];
  return "";
}

function extractWriteToolPath(message: ChatMessage): string | null {
  const name = message.toolData?.name ?? "";
  if (!isWriteToolName(name)) return null;

  const fromArgs = pathFromStructuredArgs(message.toolData?.arguments);
  if (fromArgs) return fromArgs;

  const fallbacks = [
    message.toolData?.arguments,
    message.toolData?.output,
    message.content,
  ].filter(
    (value): value is string =>
      typeof value === "string" && value.trim().length > 0,
  );
  for (const raw of fallbacks) {
    const found = pathFromText(raw);
    if (found) return found;
  }
  return null;
}

export function inlineOutputFromApiUrl(url: string) {
  const api = url.match(
    /^\/api\/agents\/([^/]+)\/(?:workspace\/download|media\/preview)\?/,
  );
  const rawPath = api && workspacePathFromAccessUrl(url);
  if (!api || !rawPath) return null;
  try {
    const agentId = decodeURIComponent(api[1]);
    const path = workspacePathForInlinePreview(rawPath, agentId);
    return path ? { agentId, path } : null;
  } catch {
    return null;
  }
}

function outputPathFromLink(href: string, ownerId: string): string | null {
  if (href.startsWith("/api/")) {
    const file = inlineOutputFromApiUrl(href);
    return file?.agentId === ownerId ? file.path : null;
  }
  try {
    const path = decodeURIComponent(href);
    if (path.startsWith("workspace://")) {
      return workspacePathForInlinePreview(
        path.slice("workspace://".length).replace(/^\/+/, ""),
        ownerId,
      );
    }
    if (/^(?:\.\/|\/)?(?:outbound|generated)\//.test(path)) {
      return workspacePathForInlinePreview(path.replace(/^\//, ""), ownerId);
    }
    return path.startsWith("/workspace/")
      ? workspacePathForInlinePreview(path, ownerId)
      : null;
  } catch {
    return null;
  }
}

function isInlineOutput(path: string): boolean {
  const docKind = getDocKind(path);
  return Boolean(
    getMediaKind(path) ||
      (docKind && docKind !== "doc" && docKind !== "ppt") ||
      /\.(?:html?|md|markdown|txt|csv|json)$/i.test(path) ||
      (/^(?:outbound|generated)\//.test(path) && isProbablyText(path)),
  );
}

/** Recover deliverable paths from completed expert writes and workspace links. */
export function collectInlineOutputRefs(
  messages: readonly ChatMessage[],
  agentId?: string | null,
): Array<{ agentId: string; path: string }> {
  const files: Array<{ agentId: string; path: string }> = [];
  for (const message of messages) {
    const ownerId = message.speakerAgentId?.trim() || agentId;
    if (
      !ownerId ||
      (message.role !== "assistant" && message.role !== "tool") ||
      message.status === "streaming" ||
      message.status === "error" ||
      message.errorInfo ||
      message.toolData?.errorCode
    ) {
      continue;
    }

    const paths = (message.editedFiles ?? []).map((path) =>
      workspacePathForInlinePreview(path, ownerId),
    );
    if (message.toolData?.output !== undefined) {
      const written = extractWriteToolPath(message);
      if (written) paths.push(workspacePathForInlinePreview(written, ownerId));
    } else if (message.role === "assistant" && !message.toolData) {
      const links = message.content.matchAll(
        /(?<!!)\[[^[\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))\s*(?:["'][^\n)]*["'])?\s*\)/g,
      );
      for (const match of links) {
        paths.push(outputPathFromLink(match[1] ?? match[2], ownerId));
      }
    }

    for (const path of paths) {
      if (path && isInlineOutput(path)) files.push({ agentId: ownerId, path });
    }
  }
  return files;
}

function addPath(
  paths: DockFileRef[],
  path: string | null,
  agentId?: string | null,
) {
  const key = path ? canonicalizeDockFilePath(path, agentId) : "";
  if (!key || !isDockListablePath(key)) return;
  // Keep the original (richer) path for folder display; dedupe collapses later.
  paths.push({
    path: normalizeDockFilePath(path!) || key,
    agentId: agentId ?? undefined,
  });
}

/**
 * Collect workspace file paths from the active thread so the docked file
 * panel can switch among written / previewable / attached files together.
 */
export function useChatFileDetection(
  _activeThreadId: string | null,
  messages: ChatMessage[],
  agentId?: string | null,
) {
  const [filePaths, setFilePaths] = useState<string[]>([]);
  const collect = useCallback(
    (msgs: ChatMessage[]): string[] => collectChatFilePaths(msgs, agentId),
    [agentId],
  );

  useEffect(() => {
    setFilePaths(collect(messages));
  }, [messages, collect]);

  return { filePaths };
}

/** Collect unique workspace file paths from a slice of chat messages. */
export function collectChatFilePaths(
  messages: ChatMessage[],
  agentId?: string | null,
): string[] {
  const paths: DockFileRef[] = [];
  for (const m of messages) {
    const ownerId = m.speakerAgentId?.trim() || agentId;
    if (m.status !== "error" && !m.errorInfo && !m.toolData?.errorCode)
      addPath(paths, extractWriteToolPath(m), ownerId);
    for (const path of m.editedFiles ?? []) {
      addPath(paths, path, ownerId);
    }
    for (const att of m.attachments ?? []) {
      if (att.workspacePath) {
        addPath(paths, att.workspacePath, ownerId);
      } else if (att.url) {
        addPath(paths, workspacePathFromAccessUrl(att.url) ?? null, ownerId);
      }
    }
    const media = collectToolMediaFromToolData(
      m.toolData,
      ownerId,
      m.attachments,
    );
    for (const file of media.files) {
      addPath(paths, workspacePathFromAccessUrl(file.url) ?? null, ownerId);
    }
    for (const img of media.images) {
      addPath(paths, workspacePathFromAccessUrl(img.url) ?? null, ownerId);
    }
    for (const video of media.videos) {
      addPath(paths, workspacePathFromAccessUrl(video.url) ?? null, ownerId);
    }
  }
  return dedupeDockFileRefs(paths, agentId).map((file) => file.path);
}
