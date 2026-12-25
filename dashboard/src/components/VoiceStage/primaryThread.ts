import type { OctopAgent } from "../../context/AgentContext";
import {
  octopThreadsApi,
  type OctopThread,
} from "../../api/modules/octopThreads";
import * as chatStore from "../../pages/Chat/hooks/chatStore";
import {
  hasPendingHitl,
  findPendingAsk,
} from "../../pages/Chat/utils/pendingHitl";
import type { ChatMessage } from "../../pages/Chat/hooks/sseHelpers";
import type { VoiceComposer } from "./voiceComposer";

export function primaryExpert(agents: OctopAgent[], owner: number) {
  const owned = agents.filter(
    (a) =>
      a.kind !== "team" &&
      !a.bridge &&
      a.is_owner !== false &&
      (a.user_id === owner || (a.user_id == null && a.is_owner)),
  );
  const named = owned.filter((a) => a.name.trim() === "小通");
  if (named.length === 1) return named[0];
  return (named.length ? named : owned).find((a) => a.is_team_primary);
}

export function voiceReply(
  messages: ChatMessage[],
  messageId: string | null,
  agentId: string,
) {
  if (!messageId) return;
  const userIndex = messages.findLastIndex((m) => m.role === "user");
  if (userIndex < 0 || messages[userIndex].id !== messageId) return;
  // A completed response can be followed by an empty thought/placeholder.
  // Keep errors, tool internals and another speaker out of the audible result.
  for (let i = messages.length - 1; i > userIndex; i--) {
    const m = messages[i];
    if (
      m.role !== "assistant" ||
      (m.speakerAgentId && m.speakerAgentId !== agentId) ||
      m.toolData ||
      m.hitlData ||
      m.decision
    )
      continue;
    if (m.errorInfo || m.status === "error") return;
    if (m.content.trim()) return m;
    const text = m.contentBlocks
      ?.filter((block) => block.type === "text")
      .map((block) => block.content)
      .join("")
      .trim();
    if (text) return { ...m, content: text };
  }
}

export function available(
  agentId: string,
  id: string,
  composer: VoiceComposer | null,
) {
  if (
    !id ||
    id === "__pending__" ||
    composer?.recording ||
    chatStore.readInputDraft(agentId, id).trim()
  )
    return false;
  if (
    composer?.agentId === agentId &&
    composer.threadId === id &&
    composer.occupied
  )
    return false;
  const state = chatStore.getSnapshot(id);
  return (
    !state.isStreaming &&
    !state.activeTurnId &&
    !state.collaboration?.active &&
    !state.pendingPlanPath &&
    !hasPendingHitl(state.messages) &&
    !findPendingAsk(state.messages)
  );
}

function privateChat(row: OctopThread) {
  return (
    row.channel_type === "dashboard" &&
    !row.project_path &&
    !row.turn_active &&
    !row.awaiting_user &&
    !row.pending_plan_path &&
    !row.collaboration?.active
  );
}

// Never borrow an unrelated recent conversation. Revalidate the saved thread
// against the authenticated server, including moves to a project or an archive.
export async function voiceThread(
  owner: number,
  agentId: string,
  pinned: string | null,
  composer: () => VoiceComposer | null,
  current: () => boolean,
) {
  const key = "octop.voice.thread." + JSON.stringify([owner, agentId]);
  const rows = await octopThreadsApi.list(agentId, 200);
  if (!current() || composer()?.recording) return;
  const active = composer();
  const visible =
    active?.owner === owner && active.agentId === agentId
      ? active.threadId
      : null;
  let saved: string | null = null;
  try {
    saved = localStorage.getItem(key);
  } catch {
    /* storage may be disabled */
  }
  for (const id of pinned ? [pinned] : [visible, saved]) {
    if (!id) continue;
    const row = rows.find((r) => r.thread_id === id);
    if (!row || !privateChat(row)) continue;
    // Late completion can leave an unfocused thread marked busy. Only a
    // newer, explicit server idle state may clear that collaboration flag.
    const local = chatStore.getSnapshot(id);
    if (
      pinned &&
      row.turn_active === false &&
      row.collaboration?.phase === "idle" &&
      local.collaboration?.active &&
      row.collaboration.updated_at > local.collaboration.updated_at &&
      !local.isStreaming &&
      !local.activeTurnId
    ) {
      chatStore.setCollaboration(id, row.collaboration);
      // A visible composer may also clear its occupied state on this update.
      await Promise.resolve();
      if (!current()) return;
    }
    if (available(agentId, id, composer())) return { id, existing: true };
  }
  if (pinned) return;
  const { thread_id: id } = await octopThreadsApi.create(agentId);
  if (!current()) return;
  try {
    localStorage.setItem(key, id);
  } catch {
    /* the open call still pins this thread */
  }
  chatStore.emitSessionEvent({
    kind: "sessionsChanged",
    sessionId: id,
    agentId,
  });
  return { id, existing: false };
}
