import { expect, it } from "vitest";
import { VoiceContext } from "./voiceContext";

it("keeps up to twelve complete exchanges, dropping the oldest first", () => {
  const context = new VoiceContext();
  expect(context.instructions()).toBe("");
  context.remember("只有问题", " ");
  context.remember("", "孤立回答");
  for (let n = 1; n <= 13; n++)
    context.remember("用户[" + n + "]", "回答[" + n + "]");
  expect(context.instructions()).not.toMatch(
    /只有问题|孤立回答|用户\[1\]|回答\[1\]/,
  );
  expect(context.instructions()).toContain("用户[2]");
  expect(context.instructions()).toContain("回答[13]");
  context.clear();
  expect(context.instructions()).toBe("");
});

it("bounds long content and keeps quoted text and Unicode inside the data", () => {
  const context = new VoiceContext();
  for (let n = 0; n < 10; n++)
    context.remember(
      "测试" + n + "😀".repeat(900) + "末尾",
      "前文".repeat(530) + '"\n最后' + n,
    );
  const prompt = context.instructions();
  const data = JSON.parse(
    prompt.split("\n").find((line) => line.startsWith("["))!,
  ) as { user: string; assistant: string }[];
  expect(data.at(-1)?.user).toMatch(/^测试9.*末尾$/);
  expect(data.at(-1)?.assistant).toContain('"\n最后9');
  expect(
    data.reduce((n, t) => n + t.user.length + t.assistant.length, 0),
  ).toBeLessThanOrEqual(4000);
  expect(prompt).not.toMatch(/\uFFFD|\\ud[89a-f][0-9a-f]{2}/i);
});
