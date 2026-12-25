import { test } from "node:test";
import assert from "node:assert/strict";
import { consumeFrame, type Message } from "../web/core.ts";
import { completeVoiceTurn, type VoiceTurn } from "../web/voiceTurn.ts";

const request: VoiceTurn = { requestId: "q2", viaVoice: true };
const question: Message = { id: "q2", role: "user", text: "查一下。" };
const previous: Message = {
  id: "a1",
  role: "assistant",
  agentId: "host",
  text: "共三单。",
  pending: false,
};
const current: Message = { ...previous, id: "a2" };
const done = { type: "done", agent_id: "host" };

test("the same answer in a new turn has a distinct identity and duplicate done is ignored", () => {
  const messages = [previous, question, current];
  const result = completeVoiceTurn(request, messages, done, "host");
  assert.deepEqual(result?.reply, { id: "a2", text: "共三单。" });
  assert.equal(completeVoiceTurn(result, messages, done, "host"), result);
  assert.equal(completeVoiceTurn(undefined, messages, done, "host"), undefined);
});
test("old replies, history replacements and incomplete or failed messages never become a voice result", () => {
  for (const messages of [
    [previous, question],
    [previous, current],
    [question, current, { ...question, id: "q3" }],
    [question, { ...current, pending: true }],
    [question, { ...current, error: "failed" }],
    [question, { ...current, agentId: "someone" }],
    [question, { ...current, text: "   " }],
    [question, { ...current, previewOnly: true }],
  ]) {
    assert.equal(
      completeVoiceTurn(request, messages, done, "host")?.reply,
      null,
    );
  }
  for (const type of ["error", "hitl_required"]) {
    const stopped = completeVoiceTurn(
      request,
      [question, current],
      { type },
      "host",
    );
    assert.equal(
      completeVoiceTurn(stopped, [question, current], done, "host")?.reply,
      null,
    );
  }
});
test("a team request waits through host done, turn.ended and members, then consumes only the final wrap-up", () => {
  let turn: VoiceTurn | undefined = request;
  let messages: Message[] = [previous, question];
  const frame = (event: Record<string, unknown>) => {
    messages = consumeFrame(messages, event, (id) => id, "team");
    turn = completeVoiceTurn(turn, messages, event, "team", "host");
    return turn;
  };
  frame({ type: "token", speaker_agent_id: "host", content: "稍等" });
  assert.equal(frame({ type: "done", speaker_agent_id: "host" }), request);
  assert.equal(frame({ type: "turn.ended" }), request);
  frame({ type: "token", agent_id: "member", content: "成员答复" });
  assert.equal(frame({ type: "done", agent_id: "member" }), request);
  const wrap = {
    speaker_agent_id: "host",
    turn_owner_agent_id: "team",
    team_wrapup: true,
  };
  assert.equal(frame({ ...wrap, type: "token", content: "结论" }), request);
  const result = frame({ ...wrap, type: "done" });
  assert.equal(result?.reply?.text, "结论");
  assert.equal(frame({ ...wrap, type: "done" }), result);
});
