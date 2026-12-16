import { afterEach, describe, expect, it, vi } from "vitest";
import {
  runWidgetCode,
  WidgetRuntimeError,
  type WidgetInput,
} from "./codeRuntime";
import { executeWidget } from "./codeRuntimeVm";

const input: WidgetInput = {
  title: "Weekly",
  scope: "Dec 1–7",
  columns: ["Stage", "Delta"],
  rows: [
    ["<review> & 'QA'", -12],
    ["Retry", 0],
  ],
  dark: false,
  width: 420,
  state: {},
  event: null,
};

describe("QuickJS widget render", () => {
  it("uses the live rows, escapes text, and retains only explicitly supplied state", async () => {
    const code = `function render({rows, width, dark, state, event}){
      if(event?.action==="choose")state.index=Number(event.value);
      const [title,n] = rows[state.index ?? 0];
      return '<svg width="'+width+'"><text>'+escapeHtml(title)+': '+n+'</text></svg>';
    }`;
    expect(await executeWidget(code, input)).toEqual({
      html: '<svg width="420"><text>&lt;review&gt; &amp; &#39;QA&#39;: -12</text></svg>',
      state: {},
    });
    const next = await executeWidget(code, {
      ...input,
      event: { action: "choose", value: "1" },
    });
    expect(next).toEqual({
      html: '<svg width="420"><text>Retry: 0</text></svg>',
      state: { index: 1 },
    });
    expect(input.state).toEqual({});
    expect(
      await executeWidget(code, {
        ...input,
        rows: [
          ["Stage", 2],
          ["Retry", 3],
        ],
        state: { index: 1 },
      }),
    ).toMatchObject({ html: '<svg width="420"><text>Retry: 3</text></svg>' });
  });
  it("does not expose browser, network, filesystem, worker APIs or an earlier VM global", async () => {
    await executeWidget(
      "globalThis.cached = 123;function render(){return 'ok'}",
      input,
    );
    const globals = [
      "window",
      "document",
      "fetch",
      "WebSocket",
      "XMLHttpRequest",
      "process",
      "require",
      "postMessage",
      "importScripts",
      "localStorage",
      "indexedDB",
      "cached",
    ];
    const code = `function render(){return JSON.stringify([${globals.map(
      (k) => "typeof " + k,
    )}])}`;
    expect(await executeWidget(code, input)).toMatchObject({
      html: JSON.stringify(globals.map(() => "undefined")),
    });
  });
  it("keeps user data named code distinct from a worker error signal", async () => {
    expect(
      await executeWidget(
        "const render = ({state, columns, rows}) => state.code + columns[0] + rows[0][0]",
        {
          ...input,
          columns: ["code"],
          rows: [["abc"]],
          state: { code: "demo" },
        },
      ),
    ).toEqual({ html: "democodeabc", state: { code: "demo" } });
  });
  it.each([
    [
      "function render() {\n  return 1",
      { code: "syntax", kind: "SyntaxError", line: 2 },
    ],
    [
      "function render(){\n  return )\n}",
      { code: "syntax", kind: "SyntaxError", line: 2 },
    ],
    [
      "function render(){\n  return missing\n}",
      { code: "runtime", kind: "ReferenceError", line: 2 },
    ],
    [
      "function render({rows}){\n  throw new Error(rows[0][0])\n}",
      { code: "runtime", line: 2 },
    ],
    ["function render(){return 'x'.repeat(60*1024*1024)}", { code: "memory" }],
    ["function render(){return 'x'.repeat(600000)}", { code: "output" }],
    [
      "function render({state}){state.cycle=state;return 'hello'}",
      { code: "state" },
    ],
    [
      "function render({state}){state.large='a'.repeat(70000);return 'hello'}",
      { code: "state" },
    ],
    ["function other(){}", { code: "render" }],
    ["async function render(){return 'html'}", { code: "render" }],
    ["function render(){return '  '}", { code: "render" }],
    ["function render(){while(true){}}", { code: "timeout" }],
  ])("returns a safe diagnostic for %s", async (code, expected) => {
    const output = await executeWidget(code, input);
    expect(output).toMatchObject(expected);
    expect(JSON.stringify(output)).not.toContain("review");
    expect(output).not.toHaveProperty("message");
  });
});

class FakeWorker {
  terminate = vi.fn();
  onmessage?: (event: MessageEvent) => void;
  onerror?: () => void;
  postMessage = vi.fn();
}

describe("widget worker lifecycle", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });
  function start() {
    const worker = new FakeWorker();
    vi.stubGlobal(
      "Worker",
      vi.fn(function () {
        return worker;
      }),
    );
    const ctl = new AbortController();
    const request = runWidgetCode("function render(){}", input, ctl.signal);
    return { worker, ctl, request };
  }
  it("does not start a worker when already cancelled", async () => {
    vi.stubGlobal("Worker", vi.fn());
    const ctl = new AbortController();
    ctl.abort();
    await expect(runWidgetCode("", input, ctl.signal)).rejects.toMatchObject({
      name: "AbortError",
    });
    expect(Worker).not.toHaveBeenCalled();
  });
  it("never sends unrelated application properties to the worker", async () => {
    const worker = new FakeWorker();
    vi.stubGlobal(
      "Worker",
      vi.fn(function () {
        return worker;
      }),
    );
    const ctl = new AbortController();
    const source = { ...input, recipe: "not-forwarded", id: "internal" };
    const request = runWidgetCode("function render(){}", source, ctl.signal);
    expect(worker.postMessage.mock.calls[0][0].input).toEqual(input);
    ctl.abort();
    await expect(request).rejects.toMatchObject({ name: "AbortError" });
  });
  it("terminates on cancellation and ignores late replies", async () => {
    const { worker, ctl, request } = start();
    ctl.abort();
    worker.onmessage?.(
      new MessageEvent("message", { data: { nodes: [], state: {} } }),
    );
    await expect(request).rejects.toMatchObject({ name: "AbortError" });
    expect(worker.terminate).toHaveBeenCalled();
  });
  it("terminates even if a worker never returns", async () => {
    vi.useFakeTimers();
    const { worker, request } = start();
    vi.advanceTimersByTime(8100);
    await expect(request).rejects.toMatchObject({ code: "timeout" });
    expect(worker.terminate).toHaveBeenCalledOnce();
  });
  it("returns only parsed nodes and releases the worker after success", async () => {
    const { worker, request } = start();
    const data = { nodes: ["Hello"], state: {} };
    worker.onmessage?.(new MessageEvent("message", { data }));
    await expect(request).resolves.toEqual(data);
    expect(worker.terminate).toHaveBeenCalledOnce();
  });
  it("converts a VM failure into a safe typed error", async () => {
    const { worker, request } = start();
    worker.onmessage?.(
      new MessageEvent("message", {
        data: { code: "runtime", kind: "TypeError", line: 2 },
      }),
    );
    await expect(request).rejects.toBeInstanceOf(WidgetRuntimeError);
    await expect(request).rejects.toMatchObject({
      code: "runtime",
      line: 2,
      kind: "TypeError",
    });
    expect(worker.terminate).toHaveBeenCalledOnce();
  });
});
