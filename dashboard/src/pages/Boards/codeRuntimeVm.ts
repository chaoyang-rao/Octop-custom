import variant from "@jitl/quickjs-singlefile-cjs-release-sync";
import {
  newQuickJSWASMModuleFromVariant,
  Scope,
  type QuickJSContext,
  type QuickJSHandle,
} from "quickjs-emscripten-core";
import type { WidgetFailure, WidgetInput } from "./codeRuntime";

type RawOutput = { html: string; state: WidgetInput["state"] };

const MAX_HTML = 512 * 1024;
const MAX_STATE = 64 * 1024;

// Runs entirely inside QuickJS. No browser functions, module loader or host objects
// are installed. Capture JSON primitives before executing user code.
const BRIDGE = `(() => {
  const { parse, stringify } = JSON;
  const isArray = Array.isArray;
  const escapes = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  globalThis.escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, ch => escapes[ch]);
  return (raw) => {
    if (typeof render !== "function") return "render";
    const input = parse(raw);
    const html = render(input);
    if (typeof html !== "string" || !html.trim()) return "render";
    if (html.length > ${MAX_HTML}) return "output";
    try {
      if (!input.state || typeof input.state !== "object" || isArray(input.state)) return "state";
      const state = stringify(input.state);
      if (!state || state.length > ${MAX_STATE}) return "state";
      return state + "\\n" + html;
    } catch {
      return "state";
    }
  };
})()`;

// Never dump guest exceptions: message, thrown object or stack frames can contain
// business data. Only standard error kinds and script-relative line numbers cross.
function diagnostic(
  vm: QuickJSContext,
  error: QuickJSHandle,
  lineCount: number,
): WidgetFailure {
  function text(key: string): string {
    return vm
      .getProp(error, key)
      .consume((value) =>
        vm.typeof(value) === "string" ? vm.getString(value) : "",
      );
  }
  const name = text("name");
  const kind =
    name === "ReferenceError" ||
    name === "TypeError" ||
    name === "RangeError" ||
    name === "SyntaxError"
      ? name
      : undefined;
  const row = Number(/widget\.js:(\d+)/.exec(text("stack"))?.[1]);
  const line = row > 0 && row <= lineCount ? row : undefined;
  const memory =
    name === "InternalError" &&
    /^(out of memory|stack overflow)$/.test(text("message"));
  return {
    code: memory ? "memory" : kind === "SyntaxError" ? "syntax" : "runtime",
    line,
    kind,
  };
}

export async function executeWidget(
  code: string,
  input: WidgetInput,
): Promise<WidgetFailure | RawOutput> {
  try {
    const engine = await newQuickJSWASMModuleFromVariant(variant);
    return Scope.withScope((scope): WidgetFailure | RawOutput => {
      const vm = scope.manage(engine.newContext());
      const deadline = performance.now() + 500;
      let interrupted = false;
      vm.runtime.setMemoryLimit(32 * 1024 * 1024);
      vm.runtime.setMaxStackSize(64 * 1024);
      vm.runtime.setInterruptHandler(
        () => (interrupted = performance.now() >= deadline),
      );
      const bridge = scope.manage(
        vm.evalCode(BRIDGE, "bridge.js", { type: "global", strict: true }),
      );
      if (bridge.error) return { code: "worker" };
      const script = scope.manage(
        vm.evalCode(code, "widget.js", { type: "global", strict: true }),
      );
      if (interrupted) return { code: "timeout" };
      const lines = code.split(/\r?\n/).length;
      if (script.error) return diagnostic(vm, script.error, lines);
      const payload = scope.manage(vm.newString(JSON.stringify(input)));
      const result = scope.manage(
        vm.callFunction(bridge.value, vm.undefined, payload),
      );
      if (interrupted) return { code: "timeout" };
      if (result.error) return diagnostic(vm, result.error, lines);
      const raw = vm.getString(result.value);
      if (raw === "render" || raw === "state" || raw === "output")
        return { code: raw };
      const split = raw.indexOf("\n");
      if (split < 1 || split > MAX_STATE) return { code: "state" };
      const state = JSON.parse(raw.slice(0, split));
      if (!state || typeof state !== "object" || Array.isArray(state))
        return { code: "state" };
      return { html: raw.slice(split + 1), state };
    });
  } catch {
    return { code: "worker" };
  }
}
