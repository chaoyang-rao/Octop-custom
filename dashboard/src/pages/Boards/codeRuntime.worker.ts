import type { WidgetInput } from "./codeRuntime";
import { executeWidget } from "./codeRuntimeVm";
import { parseWidgetMarkup } from "./widgetMarkup";

self.onmessage = async ({
  data,
}: MessageEvent<{ code: string; input: WidgetInput }>) => {
  const result = await executeWidget(data.code, data.input);
  if ("code" in result) {
    self.postMessage(result);
    return;
  }
  try {
    const nodes = parseWidgetMarkup(result.html);
    if (!nodes.length) throw new Error("Empty widget");
    self.postMessage({ nodes, state: result.state });
  } catch {
    self.postMessage({ code: "render" });
  }
};
