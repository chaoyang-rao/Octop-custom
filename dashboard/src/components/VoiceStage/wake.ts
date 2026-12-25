export const followUpMs = 120_000;
// The small Mandarin model often picks a homophone for the product name.
const call =
  /^(?:你好|您好)(?:小|晓)(?:通|同|童|彤|桐|铜|佟|桶|瞳|痛|统)[，。！、]?/u;
const pause = /^(?:停一下|暂停播报|等一下|停止播报|打断一下)[，。！、]?/u;

export type WakeState = {
  until: number;
  interrupting: boolean;
  waiting: boolean;
};
export const standby = (): WakeState => ({
  until: 0,
  interrupting: false,
  waiting: false,
});
export function wakeInput(
  state: WakeState,
  raw: string,
  final: boolean,
  speaking: boolean,
  now: number,
) {
  const text = raw.replace(/\s+/g, "");
  if (!text) return { state, stop: false };
  const called = call.test(text);
  const interrupt = called || pause.test(text);
  const stop = speaking && interrupt;
  if (speaking && !interrupt && !state.interrupting)
    return { state, stop: false };
  if (!final)
    return { state: stop ? { ...state, interrupting: true } : state, stop };
  // A partial interruption is never sufficient to submit a possibly echoed phrase.
  if (state.interrupting && !interrupt) return { state: standby(), stop };
  // Once the user opens voice mode every utterance can start a new turn.
  // Keep the old greeting optional and preserve spaces in names and numbers.
  const spoken = raw
    .trim()
    .replace(/(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])/g, "");
  const question = (called ? spoken.replace(call, "") : spoken)
    .replace(pause, "")
    .trim();
  if (/^(?:关闭免提|退出免提|停止监听)$/.test(question))
    return { state: standby(), stop: true, off: true };
  if (!question)
    return { state: { ...standby(), until: now + followUpMs }, stop };
  return { state: { ...standby(), waiting: true }, question, stop };
}
