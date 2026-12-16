import type { BoardTable } from "./types";
import type { WidgetNode } from "./widgetMarkup";

type PageTable = Pick<
  BoardTable,
  "title" | "columns" | "rows" | "scope" | "source" | "fetchedAt" | "warnings"
>;

export type WidgetSource =
  | Pick<BoardTable, "title" | "columns" | "rows" | "scope">
  | { title: string; tables: Record<string, PageTable> };

export function publicSource(input: WidgetSource): WidgetSource {
  if ("tables" in input) {
    const tables: Record<string, PageTable> = {};
    for (const [key, table] of Object.entries(input.tables)) {
      if (!/^t[1-9]\d*$/.test(key)) continue;
      const { title, columns, rows, scope, source, fetchedAt, warnings } =
        table;
      tables[key] = {
        title,
        columns,
        rows,
        scope,
        source,
        fetchedAt,
        warnings,
      };
    }
    return { title: input.title, tables };
  }
  const { title, columns, rows, scope } = input;
  return { title, columns, rows, scope };
}

export type WidgetInput = WidgetSource & {
  width: number;
  dark: boolean;
  state: Record<string, unknown>;
  event: { action: string; value: string } | null;
};

export type WidgetOutput = {
  nodes: WidgetNode[];
  state: Record<string, unknown>;
};
export type WidgetFailure = {
  code:
    | "syntax"
    | "runtime"
    | "timeout"
    | "memory"
    | "output"
    | "state"
    | "render"
    | "worker";
  line?: number;
  kind?: "ReferenceError" | "TypeError" | "RangeError" | "SyntaxError";
};

export class WidgetRuntimeError extends Error {
  readonly code: WidgetFailure["code"];
  readonly line?: number;
  readonly kind?: WidgetFailure["kind"];

  constructor(failure: WidgetFailure) {
    super(failure.code);
    this.name = "WidgetRuntimeError";
    this.code = failure.code;
    this.line = failure.line;
    this.kind = failure.kind;
  }
}

// Each render gets a disposable worker, with no shared guest heap or live timers.
// The outer deadline also covers WASM initialization and long native operations.
export function runWidgetCode(
  code: string,
  input: WidgetInput,
  signal: AbortSignal,
): Promise<WidgetOutput> {
  return new Promise((resolve, reject) => {
    const aborted = () => new DOMException("Aborted", "AbortError");
    if (signal.aborted) {
      reject(aborted());
      return;
    }
    let worker: Worker;
    try {
      worker = new Worker(new URL("./codeRuntime.worker.ts", import.meta.url), {
        type: "module",
      });
    } catch {
      reject(new WidgetRuntimeError({ code: "worker" }));
      return;
    }
    const timer = setTimeout(() => finish({ code: "timeout" }), 8000);
    const abort = () => {
      cleanup();
      reject(aborted());
    };
    function cleanup() {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
      worker.terminate();
    }
    function finish(result: WidgetOutput | WidgetFailure) {
      cleanup();
      if ("code" in result) reject(new WidgetRuntimeError(result));
      else resolve(result);
    }
    signal.addEventListener("abort", abort, { once: true });
    worker.onmessage = (event: MessageEvent<WidgetOutput | WidgetFailure>) =>
      finish(event.data);
    worker.onerror = worker.onmessageerror = () => finish({ code: "worker" });
    try {
      // Forward only the public render contract, even if a caller passes a
      // richer object containing a query recipe or application identifiers.
      const { width, dark, state, event } = input;
      const snapshot: WidgetInput = {
        ...publicSource(input),
        width,
        dark,
        state,
        event: event ? { action: event.action, value: event.value } : null,
      };
      worker.postMessage({ code, input: snapshot });
    } catch {
      finish({ code: "worker" });
    }
  });
}
