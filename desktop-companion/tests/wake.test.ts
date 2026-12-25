import { test } from "node:test";
import assert from "node:assert/strict";
import { standby, wakeInput } from "../web/wake.ts";
test("direct speech is accepted on an open stage, including after idle; playback still filters echo", () => {
  const idle = standby();
  assert.equal(
    wakeInput(idle, "查看昨天", true, false, 100).question,
    "查看昨天",
  );
  const awake = wakeInput(idle, "你 好 小 桐", true, false, 100);
  assert.equal(
    wakeInput(awake.state, "继续", true, false, 11500).question,
    "继续",
  );
  assert.equal(
    wakeInput(awake.state, "继续", true, false, 121000).question,
    "继续",
  );
  assert.equal(
    wakeInput(awake.state, "继续", true, true, 1000).question,
    undefined,
  );
  const cut = wakeInput(idle, "等一下", false, true, 500);
  assert.ok(cut.stop);
  assert.equal(
    wakeInput(cut.state, "等一下 只看 东莞仓", true, false, 800).question,
    "只看东莞仓",
  );
  assert.equal(
    wakeInput(cut.state, "识别修正", true, false, 800).question,
    undefined,
  );
  assert.equal(
    wakeInput(idle, "你好小通 查询报表", true, false, 100).question,
    "查询报表",
  );
  assert.equal(wakeInput(idle, "你好小通关闭免提", true, false, 100).off, true);
});

test("Mandarin recognizer may segment the wake word or use a homophone", () => {
  for (const s of ["你好 小  通", "你 好 小童", "您好 晓彤"]) {
    const ready = wakeInput(standby(), s, true, false, 100);
    assert.equal(ready.state.until, 120100);
    assert.equal(ready.question, undefined);
  }
});
