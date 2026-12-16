import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useTheme } from "../../context/ThemeContext";
import {
  publicSource,
  runWidgetCode,
  type WidgetSource,
  WidgetRuntimeError,
  type WidgetInput,
} from "./codeRuntime";
import type { BoardTable, BoardPoint } from "./types";
import { frameDocument } from "./widgetFrame";

type Props = {
  code: string;
  table: BoardTable;
  onPoint?: (point: BoardPoint) => void;
  onReady?: (error: string | null, diagnostic?: string) => void;
};

export default function CodeWidget({ code, table, onPoint, onReady }: Props) {
  return (
    <WidgetDisplay
      code={code}
      input={table}
      onReady={onReady}
      onPoint={
        onPoint
          ? (_key, point) => onPoint({ ...point, source: table.source })
          : undefined
      }
    />
  );
}

type DisplayProps = {
  code: string;
  input: WidgetSource;
  onPoint?: (key: string, point: BoardPoint) => void;
  onReady?: Props["onReady"];
};

export function WidgetDisplay({ input, ...props }: DisplayProps) {
  // A revision change unmounts the old frame before displaying new data. An
  // identical re-render keeps the private port and local interaction state.
  const snapshot = JSON.stringify(publicSource(input));
  const [rev, setRev] = useState({ code: props.code, snapshot, id: 0 });
  if (rev.code !== props.code || rev.snapshot !== snapshot) {
    setRev({ code: props.code, snapshot, id: rev.id + 1 });
    return null;
  }
  return <DisplayFrame key={rev.id} {...props} snapshot={snapshot} />;
}

function DisplayFrame({
  code,
  snapshot,
  onReady,
  onPoint,
}: Omit<DisplayProps, "input"> & { snapshot: string }) {
  const { t } = useTranslation();
  const { isDark } = useTheme();
  const [doc] = useState(frameDocument);
  const frame = useRef<HTMLIFrameElement>(null);
  const [port, setPort] = useState<MessagePort>();
  const connected = useRef(false);
  const [height, setHeight] = useState(110);
  const [error, setError] = useState("");
  const [ready, setReady] = useState(false);
  const callbacks = useRef({ onPoint, onReady, t });
  callbacks.current = { onPoint, onReady, t };
  const canPick = !!onPoint;

  // A fresh, private port is created for this frame only. Neither the guest
  // program nor its rendered markup has access to the dashboard document.
  function connect() {
    const content = frame.current?.contentWindow;
    if (!content || connected.current) return;
    connected.current = true;
    const channel = new MessageChannel();
    content.postMessage("board:display", "*", [channel.port2]);
    setPort(channel.port1);
  }
  useEffect(() => () => port?.close(), [port]);
  useEffect(() => {
    const element = frame.current;
    if (!port || !element) return;
    const source = JSON.parse(snapshot) as WidgetSource;
    const page = "tables" in source;
    let width = 0;
    let state: WidgetInput["state"] = {};
    let running: AbortController | undefined;
    let timer: number;
    let requestId = 0;
    let measured = 0;
    let stopped = false;
    setReady(false);
    setError("");
    function fail(reason: unknown) {
      const failure =
        reason instanceof WidgetRuntimeError
          ? reason
          : new WidgetRuntimeError({ code: "render" });
      const diagnostic = [failure.code, failure.kind, failure.line]
        .filter(Boolean)
        .join(":");
      const { t } = callbacks.current;
      const message =
        t("boards.code.errors." + failure.code) +
        (failure.line
          ? " " + t("boards.code.atLine", { line: failure.line })
          : "");
      setError(message);
      setReady(false);
      callbacks.current.onReady?.(message, diagnostic);
    }
    async function draw(event: WidgetInput["event"]) {
      running?.abort();
      const controller = new AbortController();
      running = controller;
      const revision = ++requestId;
      try {
        const output = await runWidgetCode(
          code,
          { ...source, width, dark: isDark, event, state },
          controller.signal,
        );
        if (controller.signal.aborted || stopped) return;
        state = output.state;
        measured = 0;
        port!.postMessage({
          page,
          nodes: output.nodes,
          dark: isDark,
          revision,
          canPick,
        });
      } catch (reason) {
        if (!controller.signal.aborted && !stopped) fail(reason);
      } finally {
        if (running === controller) running = undefined;
      }
    }
    port.onmessage = ({ data }) => {
      if (stopped || !data || data.revision !== requestId) return;
      if (data.kind === "painted") {
        setError("");
        setReady(true);
        callbacks.current.onReady?.(null);
      } else if (data.kind === "error") fail(null);
      else if (data.kind === "size" && Number.isFinite(data.height)) {
        const next = Math.max(
          40,
          Math.min(page ? 32768 : 640, Math.ceil(data.height) + (page ? 0 : 2)),
        );
        if (next !== measured) {
          measured = next;
          setHeight(next);
        }
      } else if (
        data.kind === "action" &&
        typeof data.action === "string" &&
        typeof data.value === "string"
      ) {
        void draw({ action: data.action, value: data.value });
      } else if (data.kind === "point" && canPick) {
        const { row, col } = data;
        if (
          !Number.isSafeInteger(row) ||
          !Number.isSafeInteger(col) ||
          row < 0 ||
          col < 0
        )
          return;
        const key = page ? data.table : "";
        if (
          page &&
          (typeof key !== "string" ||
            !Object.prototype.hasOwnProperty.call(source.tables, key))
        )
          return;
        const table = page ? source.tables[key] : source;
        const cells = table.rows[row],
          field = table.columns[col];
        if (!cells || !field || cells[col] == null) return;
        callbacks.current.onPoint?.(key, {
          field,
          value: cells[col],
          source: page ? source.tables[key].source : undefined,
          scope: table.scope,
          row: Object.fromEntries(
            table.columns.map((name, i) => [name, cells[i]]),
          ),
        });
      }
    };
    function measure() {
      const next = Math.floor(element!.getBoundingClientRect().width);
      if (!next || next === width) return;
      width = next;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => void draw(null), 70);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    measure();
    return () => {
      stopped = true;
      running?.abort();
      port.onmessage = null;
      window.clearTimeout(timer);
      observer.disconnect();
    };
  }, [port, code, snapshot, isDark, canPick]);
  return (
    <div style={{ position: "relative", width: "100%", minWidth: 0 }}>
      {!ready && (
        <div
          role={error ? "alert" : "status"}
          style={{
            fontSize: 13,
            color: error
              ? "var(--fn-color-error-text)"
              : "var(--fn-text-secondary)",
          }}
        >
          {error || t("boards.code.running")}
        </div>
      )}
      <iframe
        ref={frame}
        title={t("boards.code.frame")}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        srcDoc={doc}
        onLoad={connect}
        style={{
          border: 0,
          display: "block",
          visibility: ready ? "visible" : "hidden",
          width: "100%",
          height: ready ? height : 1,
        }}
      />
    </div>
  );
}
