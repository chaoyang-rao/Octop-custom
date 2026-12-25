import { useEffect, useCallback, useRef, useState, useContext } from "react";
import { flushSync } from "react-dom";
import { useTranslation } from "react-i18next";
import { useVoiceOutputContext } from "../../context/VoiceOutputContext";
import { useAgent, type OctopAgent } from "../../context/AgentContext";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { isAgentChatReady } from "../../utils/agentError";
import { octopThreadsApi } from "../../api/modules/octopThreads";
import {
  useChat,
  convertHistoryMessages,
  type ChatMessage,
} from "../../pages/Chat/hooks/useChat";
import * as chatStore from "../../pages/Chat/hooks/chatStore";
import {
  hasPendingHitl,
  findPendingAsk,
} from "../../pages/Chat/utils/pendingHitl";
import { VoiceComposerContext } from "./voiceComposer";
import {
  available,
  primaryExpert,
  voiceThread,
  voiceReply,
} from "./primaryThread";
import VoiceStage from "./VoiceStage";
import { localInput } from "./localInput";
import { preferences, speechProfile } from "./preferences";
import zh from "./zh.json";
import en from "./en.json";
import "./ChatWake.css";

export function ChatWake() {
  const user = useCurrentUser();
  const { agents } = useAgent();
  const agent = user && primaryExpert(agents, user.id);
  if (!user || !agent) return null;
  return (
    <PrimaryWake
      key={JSON.stringify([user.id, user.username, agent.agent_id])}
      owner={user.id}
      agent={agent}
    />
  );
}

function PrimaryWake({ owner, agent }: { owner: number; agent: OctopAgent }) {
  const { i18n } = useTranslation();
  const english = i18n.language?.startsWith("en");
  const labels = english ? en : zh;
  const sound = useVoiceOutputContext();
  const composer = useContext(VoiceComposerContext);
  const agentId = agent.agent_id;
  const [thread, setThread] = useState<string | null>(null);
  const [messageId, setMessageId] = useState<string | null>(null);
  const [recovered, setRecovered] = useState<{
    id: string;
    reply?: ChatMessage;
  }>();
  const [notice, setNotice] = useState<{ id: string; content: string }>();
  const [preparing, setPreparing] = useState(false);
  const epoch = useRef(0);
  const active = useRef(false);
  const onChange = useCallback((enabled: boolean) => {
    active.current = enabled;
    if (!enabled) {
      epoch.current++;
      setThread(null);
      setMessageId(null);
      setNotice(undefined);
      setRecovered(undefined);
      setPreparing(false);
    }
  }, []);
  const { messages, isStreaming, collaboration, loadHistory, sendMessage } =
    useChat(thread, agentId, false, false);
  const ready = isAgentChatReady(agent.state, agent);
  const paused =
    !!thread && (hasPendingHitl(messages) || !!findPendingAsk(messages));
  const resolved = recovered && recovered.id === messageId;
  const busy =
    !!thread &&
    !!messageId &&
    !resolved &&
    (isStreaming || !!collaboration?.active);
  const reply =
    notice ??
    (resolved ? recovered.reply : voiceReply(messages, messageId, agentId));
  const hasToolCall = (() => {
    if (!messageId) return false;
    const idx = messages.findLastIndex((m) => m.role === "user");
    if (idx < 0 || messages[idx].id !== messageId) return false;
    return messages.slice(idx + 1).some((m) => !!m.toolData);
  })();
  const checkingDelegation =
    !!thread &&
    !!messageId &&
    !paused &&
    !resolved &&
    !busy &&
    !!reply &&
    !notice &&
    hasToolCall;
  const settling = !!(thread && messageId && !paused && !resolved && !reply);
  const watching = !paused && (busy || settling || checkingDelegation);
  useEffect(() => {
    if (!thread || !messageId || !watching) return;
    const turn = epoch.current;
    let disposed = false;
    let timer: number;
    let deadline: number;
    let nextProbe: number;
    let observed = chatStore.getSnapshot(thread);
    let reattached = false;
    let misses = 0;
    const current = () =>
      !disposed && active.current && epoch.current === turn && !document.hidden;
    const finish = (answer?: ChatMessage) => {
      if (!current()) return;
      disposed = true;
      window.clearTimeout(timer);
      window.clearTimeout(deadline);
      setRecovered({ id: messageId, reply: answer });
    };
    // The deadline limits loss of contact, not the length of an expert job.
    // Only evidence of progress or a confirmed active turn renews it.
    const progressed = (state: typeof observed) => {
      const changed =
        observed.messages !== state.messages ||
        observed.collaboration?.updated_at !== state.collaboration?.updated_at;
      observed = state;
      return changed && (state.isStreaming || state.collaboration?.active);
    };
    const renew = () => {
      window.clearTimeout(deadline);
      deadline = window.setTimeout(() => finish(), 90000);
      nextProbe = Date.now() + 30000;
    };
    // Prefer the live store. Probe long quiet turns sparingly, even when a
    // socket looks connected. Never replay the request or change chat focus.
    const check = async () => {
      if (!current()) return;
      const state = chatStore.getSnapshot(thread);
      if (
        state.messages.findLast((m) => m.role === "user")?.id !== messageId ||
        hasPendingHitl(state.messages) ||
        findPendingAsk(state.messages)
      )
        return finish();
      const streaming = state.isStreaming || state.collaboration?.active;
      if (
        streaming &&
        chatStore.hasLiveSocket(thread) &&
        !reattached &&
        Date.now() < nextProbe
      ) {
        timer = window.setTimeout(check, 3000);
        return;
      }
      try {
        const page = await octopThreadsApi.history(agentId, thread, {
          limit: 100,
        });
        if (!current()) return;
        const latest = chatStore.getSnapshot(thread);
        if (
          page.thread_id !== thread ||
          page.project_path ||
          page.hitl_pending ||
          page.collaboration?.phase === "waiting_user" ||
          latest.messages.findLast((m) => m.role === "user")?.id !==
            messageId ||
          hasPendingHitl(latest.messages) ||
          findPendingAsk(latest.messages)
        )
          return finish();
        const same =
          page.messages.findLast((m) => m.role === "user")?.id === messageId;
        const running =
          (latest.collaboration?.active &&
            page.collaboration &&
            page.collaboration.updated_at < latest.collaboration.updated_at) ||
          page.turn_active ||
          page.collaboration?.active ||
          page.delegation_pending ||
          page.history_loading;
        if (
          same &&
          (page.turn_active ||
            page.collaboration?.active ||
            page.delegation_pending)
        ) {
          misses = 0;
          renew();
        }
        // Rebind at most once, only to observe the exact interrupted turn.
        // A subscribe never sends user_turn and clears stale streaming state
        // once the server reports idle.
        if (
          same &&
          latest.isStreaming &&
          !reattached &&
          !chatStore.hasLiveSocket(thread)
        ) {
          reattached = true;
          void chatStore.attachThread(thread, agentId, thread).catch(() => {});
        }
        if (!running) {
          if (!same && !streaming) return finish();
          const answer = same
            ? voiceReply(
                convertHistoryMessages(page.messages, agentId),
                messageId,
                agentId,
              )
            : undefined;
          if (answer || ++misses >= 2) {
            finish(answer);
            if (same && latest.collaboration?.active && page.collaboration)
              chatStore.setCollaboration(thread, page.collaboration);
            return;
          }
        }
        timer = window.setTimeout(check, running ? 4500 : 1000);
      } catch {
        if (current()) timer = window.setTimeout(check, 4500);
      }
    };
    // Observe progress at the time it arrives, even during a stalled history
    // request. A socket that stays open without progress is not sufficient.
    const unsubscribe = chatStore.subscribe(thread, () => {
      if (current() && progressed(chatStore.getSnapshot(thread))) renew();
    });
    timer = window.setTimeout(check, checkingDelegation ? 0 : 350);
    renew();
    return () => {
      disposed = true;
      unsubscribe();
      window.clearTimeout(timer);
      window.clearTimeout(deadline);
    };
  }, [thread, messageId, watching, agentId, checkingDelegation]);
  const title = ready
    ? english
      ? "Voice chat with Xiaotong"
      : "语音对话 · 小通"
    : english
    ? "Start Xiaotong to use voice"
    : "请先启动小通专家";
  const send = async (text: string) => {
    if (!active.current || !ready || preparing || busy || settling || paused)
      return;
    const turn = ++epoch.current;
    const current = () =>
      active.current && turn === epoch.current && !document.hidden;
    const draft = () => composer?.current ?? null;
    const reject = (occupied: boolean) => {
      if (!current()) return;
      setNotice({
        id: "voice-status:" + turn,
        content: occupied
          ? english
            ? "This chat is busy or needs confirmation. Your request was not submitted."
            : "当前会话忙或需要确认，本次请求未提交。"
          : english
          ? "Unable to confirm submission. Check the chat before retrying."
          : "无法确认提交状态，请先查看聊天。",
      });
    };
    // Ensure even a fast validation failure has a distinct busy → reply edge.
    flushSync(() => {
      setMessageId(null);
      setRecovered(undefined);
      setNotice(undefined);
      setPreparing(true);
    });
    try {
      const target = await voiceThread(owner, agentId, thread, draft, current);
      if (!current()) return;
      if (!target) return reject(true);
      const { id } = target;
      // A just-created voice thread already owns its local messages. The
      // history hook deliberately skips populated caches, so it never sets
      // historyHydrated on those threads. Do not reject their next turn.
      const before = chatStore.getSnapshot(id);
      if (
        target.existing &&
        ((!before.historyHydrated && !before.messages.length) ||
          chatStore.isHistoryStale(id))
      ) {
        await loadHistory(id);
        const after = chatStore.getSnapshot(id);
        if (
          (!after.historyHydrated && !after.messages.length) ||
          chatStore.isHistoryStale(id)
        )
          return reject(false);
      }
      if (!current()) return;
      if (!available(agentId, id, draft())) return reject(true);
      setThread(id);
      setMessageId(sendMessage(text, "", agentId, undefined, id));
    } catch {
      reject(false);
    } finally {
      if (current()) setPreparing(false);
    }
  };
  return (
    <span className="octop-brand-voice octop-desktop-no-drag" title={title}>
      <VoiceStage
        labels={labels}
        entryTitle={title}
        expert={agent.name}
        realtime={{ owner, primary: true }}
        disabled={!ready || paused}
        blocked={preparing || busy || settling || checkingDelegation}
        thread={thread}
        speaking={!!sound.speakingId}
        reply={reply?.content}
        replyId={reply?.id}
        onSpeak={(text) => {
          if (reply) sound.speak(reply.id, text);
        }}
        onStop={sound.stop}
        source={(signal, events) => {
          if (composer?.current?.recording)
            throw new Error(
              english ? "Finish dictation first" : "请先结束当前听写。",
            );
          return localInput(
            signal,
            events,
            speechProfile(preferences(owner), agent.name),
          );
        }}
        onChange={onChange}
        onSend={(text) => void send(text)}
      />
    </span>
  );
}
