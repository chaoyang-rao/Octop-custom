import { render, screen, fireEvent, act } from "@testing-library/react";
import { afterEach, it, vi, expect } from "vitest";
import { VoicePreferences, type Preview } from "./VoicePreferences";
import { preferences } from "./preferences";
import { qwenVoices } from "./qwenVoices";

const cloudPreview = vi.hoisted(() =>
  vi.fn<
    (owner: number, id: string, done: (error?: string) => void) => () => void
  >(),
);
vi.mock("./qwen", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./qwen")>()),
  previewQwen: cloudPreview,
}));

afterEach(() => {
  localStorage.clear();
  cloudPreview.mockReset();
  vi.unstubAllGlobals();
});
const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => fireEvent.click(button(name));
function bridge(active = "Maia", spent = 1.23) {
  const postMessage = vi.fn(
    async ({ op, voice }: { op: string; voice: string }) => {
      if (op === "select") active = voice;
      return { voice: active, configured: true, spent };
    },
  );
  vi.stubGlobal("webkit", {
    messageHandlers: { octopRealtime: { postMessage } },
  });
  return postMessage;
}
const local: Preview = () => () => {};
it("does not expose configuration outside the native trial or while signed out", () => {
  const view = render(<VoicePreferences owner={7} preview={local} />);
  expect(view.container).toBeEmptyDOMElement();
  const postMessage = bridge();
  view.rerender(<VoicePreferences owner={0} preview={local} />);
  expect(view.container).toBeEmptyDOMElement();
  expect(postMessage).not.toHaveBeenCalled();
});
it("lets the user directly select any available voice and choose local mode", async () => {
  const postMessage = bridge();
  render(<VoicePreferences owner={7} preview={local} />);
  await screen.findByRole("button", { name: "四月" });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: /^试听 / })).toHaveLength(
    qwenVoices.length + 1,
  );
  expect(screen.queryByText("晓贝")).not.toBeInTheDocument();
  expect(button("四月")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText(/1.23/)).toBeVisible();
  await act(async () => click("泽恩"));
  expect(button("泽恩")).toHaveAttribute("aria-pressed", "true");
  expect(postMessage).toHaveBeenLastCalledWith({
    owner: 7,
    op: "select",
    voice: "Zane",
  });
  expect(screen.getByText(/已保存，下一次通话生效/)).toBeVisible();
  expect(JSON.stringify(localStorage)).not.toContain("Zane");
  await act(async () => click("小通"));
  expect(button("小通")).toHaveAttribute("aria-pressed", "true");
  expect(postMessage).toHaveBeenLastCalledWith({
    owner: 7,
    op: "select",
    voice: "",
  });
  expect(cloudPreview).not.toHaveBeenCalled();
});
it("keeps the previous voice selected when the host rejects a save", async () => {
  const post = bridge();
  render(<VoicePreferences owner={1} preview={local} />);
  await screen.findByRole("button", { name: "清欢" });
  post.mockRejectedValueOnce(new Error("private host detail"));
  await act(async () => click("清欢"));
  expect(screen.getByRole("alert")).toHaveTextContent("音色未切换");
  expect(screen.queryByText(/private host/)).toBeNull();
  expect(button("四月")).toHaveAttribute("aria-pressed", "true");
});
it("does not save a preview, cancels stale playback and keeps errors separate from selection", async () => {
  const stop = vi.fn();
  cloudPreview.mockReturnValue(stop);
  const post = bridge();
  const view = render(<VoicePreferences owner={4} preview={local} />);
  await screen.findByRole("button", { name: "试听 四月" });
  click("试听 清欢");
  expect(cloudPreview).toHaveBeenCalledWith(
    4,
    "Liora Mira",
    expect.any(Function),
  );
  click("试听 予安");
  expect(stop).toHaveBeenCalledOnce();
  act(() => cloudPreview.mock.calls[0][2]("no_audio"));
  expect(button("停止试听 予安")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await act(async () => cloudPreview.mock.calls[1][2]("no_audio"));
  expect(screen.getByRole("alert")).toHaveTextContent("没有返回试听音频");
  expect(button("四月")).toHaveAttribute("aria-pressed", "true");
  expect(post.mock.calls.some(([args]) => args.op === "select")).toBe(false);
  click("试听 泽恩");
  view.unmount();
  expect(stop).toHaveBeenCalledTimes(2);
});
it("keeps local playback available at the budget limit and cancels on account changes", async () => {
  bridge("Maia", 30);
  const stop = vi.fn();
  const preview = vi.fn<Preview>(() => stop);
  const view = render(<VoicePreferences owner={1} preview={preview} />);
  await screen.findByRole("button", { name: "试听 四月" });
  expect(button("试听 四月")).toBeDisabled();
  click("试听 小通");
  expect(preview).toHaveBeenCalledOnce();
  await act(async () =>
    view.rerender(<VoicePreferences owner={2} preview={preview} />),
  );
  expect(stop).toHaveBeenCalledOnce();
});
it("saves personal terms separately and never submits invalid terms when switching voices", async () => {
  bridge();
  render(<VoicePreferences owner={9} preview={local} />);
  await screen.findByRole("button", { name: "四月" });
  fireEvent.click(screen.getByText("转写与业务词"));
  const words = screen.getByRole("textbox", { name: "我的业务词" });
  fireEvent.change(words, { target: { value: "价格=123" } });
  expect(button("保存转写设置")).toBeDisabled();
  await act(async () => click("林川野"));
  expect(button("林川野")).toHaveAttribute("aria-pressed", "true");
  expect(preferences(9).terms).toBe("");
  fireEvent.change(words, { target: { value: "北坡配件" } });
  click("保存转写设置");
  expect(preferences(9)).toEqual({
    engine: "business",
    terms: "北坡配件",
    voice: 0,
  });
});

it("only lists current 3.8 voices and keeps the six original options first", () => {
  const ids = qwenVoices.map(([id]) => id);
  expect(ids.slice(0, 6)).toEqual([
    "Maia",
    "Liora Mira",
    "Katerina",
    "Zane",
    "Theo Calm",
    "Raymond",
  ]);
  expect(new Set(ids).size).toBe(ids.length);
  expect(ids).toContain("longanlingxin");
  expect(ids).not.toContain("Cherry");
  expect(ids).not.toContain("Ethan");
});
it("filters by Chinese name and English ID without changing the selected or local voice", async () => {
  const post = bridge("Sigga");
  const stop = vi.fn();
  cloudPreview.mockReturnValue(stop);
  render(<VoicePreferences owner={7} preview={local} />);
  const search = await screen.findByRole("searchbox", { name: "搜索音色" });
  const filter = (value: string) =>
    fireEvent.change(search, { target: { value } });
  filter("海娜");
  expect(button("海娜 · Griet")).toHaveAttribute("aria-pressed", "false");
  expect(button("海娜 · Sigga")).toHaveAttribute("aria-pressed", "true");
  click("试听 海娜 · Griet");
  expect(cloudPreview).toHaveBeenCalledWith(7, "Griet", expect.any(Function));
  filter("eliska");
  expect(stop).toHaveBeenCalledOnce();
  expect(screen.getByText("海娜 · Sigga")).toBeVisible();
  await act(async () => click("艾莉卡"));
  expect(post).toHaveBeenLastCalledWith({
    owner: 7,
    op: "select",
    voice: "Eliška",
  });
  filter("not-a-voice");
  expect(screen.getByText("没有匹配的音色")).toBeVisible();
  expect(button("小通")).toBeVisible();
  click("清除搜索");
  expect(button("艾莉卡")).toHaveAttribute("aria-pressed", "true");
  expect(button("龙安灵心")).toBeVisible();
});
