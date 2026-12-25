import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { VoiceCaption } from "./VoiceCaption";

it("shows only the current transcript and disappears on clear", () => {
  const { rerender } = render(<VoiceCaption speaker="user" text="查询东" />);
  const live = screen.getByRole("status");
  expect(live).toHaveAttribute("data-speaker", "user");
  expect(live.textContent).toBe("查询东");
  rerender(<VoiceCaption speaker="user" text="查询东莞仓" />);
  expect(screen.getByRole("status")).toBe(live);
  expect(live.textContent).toBe("查询东莞仓");
  rerender(<VoiceCaption speaker="assistant" text="一共有 31 单。" />);
  expect(live).toHaveAttribute("data-speaker", "assistant");
  expect(live.textContent).toBe("一共有 31 单。");
  expect(screen.queryByRole("button")).toBeNull();
  rerender(<VoiceCaption speaker="assistant" text="   " />);
  expect(screen.queryByRole("status")).toBeNull();
});

it("retains the complete text for reflow and renders new chunks as plain text", () => {
  const text = "东莞仓 2026-12-25，".repeat(50);
  const { rerender } = render(<VoiceCaption speaker="assistant" text={text} />);
  const tail = "最后一笔 <b>UQC</b>。";
  rerender(<VoiceCaption speaker="assistant" text={text + tail} />);
  const live = screen.getByRole("status");
  expect(live.textContent).toBe(text + tail);
  expect(live.querySelector("b")).toBeNull();
});
