import type { ChatMessage } from "../pages/Chat/hooks/useChat";
import type { AssistantTurnSplit } from "../pages/Chat/utils/messageContent";
import {
  collectInlineOutputRefs,
  inlineOutputFromApiUrl,
} from "../pages/Chat/hooks/useChatFileDetection";
import {
  getMediaKind,
  type MediaKind,
} from "../pages/Agent/Workspace/utils/mediaKind";
import {
  agentMediaPreviewUrl,
  collectToolMediaFromToolData,
  workspaceDownloadUrl,
  type ToolMediaItem,
} from "./toolMediaBlocks";

export type TurnToolFile = {
  url: string;
  filename?: string;
  agentId?: string | null;
  inlineMedia?: { kind: MediaKind; url: string };
};

export type TurnToolMedia = {
  images: ToolMediaItem[];
  videos: ToolMediaItem[];
  files: TurnToolFile[];
};

export function collectTurnToolMedia(
  split: AssistantTurnSplit,
  agentId?: string | null,
  completedMessages: readonly ChatMessage[] = [],
): TurnToolMedia {
  const images: ToolMediaItem[] = [];
  const videos: ToolMediaItem[] = [];
  const files: TurnToolFile[] = [];

  for (const msg of split?.tools ?? []) {
    const owner = msg.speakerAgentId?.trim() || agentId;
    const batch = collectToolMediaFromToolData(
      msg.toolData,
      owner,
      msg.attachments,
    );
    images.push(...batch.images);
    videos.push(...batch.videos);
    files.push(
      ...batch.files.map((file) => ({
        ...file,
        agentId: inlineOutputFromApiUrl(file.url)?.agentId ?? owner,
      })),
    );
  }

  const shown = new Set<string>();
  for (const { url } of [...images, ...videos, ...files]) {
    const ref = inlineOutputFromApiUrl(url);
    if (ref) shown.add(workspaceDownloadUrl(ref.agentId, ref.path));
  }
  for (const ref of collectInlineOutputRefs(completedMessages, agentId)) {
    const url = workspaceDownloadUrl(ref.agentId, ref.path);
    if (shown.has(url)) continue;
    shown.add(url);
    const mediaKind = getMediaKind(ref.path);
    files.push({
      url,
      filename: ref.path.split("/").pop(),
      agentId: ref.agentId,
      inlineMedia: mediaKind
        ? { kind: mediaKind, url: agentMediaPreviewUrl(ref.agentId, ref.path) }
        : undefined,
    });
  }

  return { images, videos, files };
}

export function collectMessageToolMedia(
  message: ChatMessage,
  agentId?: string | null,
): TurnToolMedia {
  return collectToolMediaFromToolData(
    message.toolData,
    agentId,
    message.attachments,
  );
}
