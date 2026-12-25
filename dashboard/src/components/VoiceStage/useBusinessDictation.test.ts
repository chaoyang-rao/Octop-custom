import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useBusinessDictation } from "./useBusinessDictation";
import type { InputEvents } from "./VoiceStage";
it("flushes the final syllable and excludes transcripts arriving in a different chat", async () => {
  const apply = vi.fn();
  const view = renderHook(
    ({ id }) => useBusinessDictation(id, "已有内容", apply, vi.fn()),
    { initialProps: { id: "one" } },
  );
  let events: InputEvents;
  await act(() =>
    view.result.current.start(async (_, e) => {
      events = e;
      e.onFinish?.(async () => e.text("负利润", true));
    }),
  );
  act(() => events.text("负利", false));
  expect(apply).toHaveBeenLastCalledWith("已有内容 负利");
  await act(() => view.result.current.stop());
  expect(apply).toHaveBeenLastCalledWith("已有内容 负利润");
  await act(() =>
    view.result.current.start(async (_, e) => {
      events = e;
    }),
  );
  view.rerender({ id: "two" });
  act(() => events.text("其他会话", true));
  expect(apply).toHaveBeenCalledTimes(2);
});
