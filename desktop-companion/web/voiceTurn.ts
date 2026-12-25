import type { Message } from "./core.ts";

export type VoiceTurn = {
  requestId: string;
  viaVoice: boolean;
  // undefined while waiting, null when the turn ended without a usable answer.
  reply?: Pick<Message, "id" | "text"> | null;
};

export function completeVoiceTurn(
  turn: VoiceTurn | undefined,
  messages: Message[],
  frame: Record<string, unknown>,
  agentId: string,
  teamHost?: string,
): VoiceTurn | undefined {
  if (!turn || turn.reply !== undefined) return turn;
  if (
    frame.type === "error" ||
    (turn.viaVoice && frame.type === "hitl_required")
  )
    return { ...turn, reply: null };
  // The team host's first done and turn.ended precede the member results.
  if (
    frame.type !== "done" ||
    frame.team_member_continuing ||
    (frame.turn_owner_agent_id &&
      frame.turn_owner_agent_id !== agentId &&
      !frame.team_wrapup) ||
    (teamHost && frame.team_wrapup !== true)
  )
    return turn;
  const speaker = String(
    frame.speaker_agent_id ?? frame.agent_id ?? frame.agent ?? agentId,
  );
  if (speaker !== agentId && speaker !== teamHost) return turn;

  for (let i = messages.length - 1; i >= 0; i--) {
    const question = messages[i];
    if (question.role !== "user") continue;
    if (question.id !== turn.requestId || question.delivery === "failed") break;
    const answer = messages
      .slice(i + 1)
      .reverse()
      .find(
        (m) =>
          m.role === "assistant" &&
          m.agentId === speaker &&
          !!m.teamWrapup === !!teamHost,
      );
    if (
      answer &&
      answer.pending === false &&
      !answer.error &&
      !answer.previewOnly &&
      answer.text.trim()
    )
      return { ...turn, reply: { id: answer.id, text: answer.text } };
    break;
  }
  return { ...turn, reply: null };
}
