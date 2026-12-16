import { request } from "../request";
import type {
  BoardTemplate,
  ShareInput,
  SharingMode,
  TemplateCopy,
  TemplateLibrary,
} from "../types/boardShares";

const path = "/boards/templates";

export function listTemplates(local: boolean, signal: AbortSignal) {
  return request<TemplateLibrary>(`${path}?local=${local}`, {
    cache: "no-store",
    signal,
  });
}

export function publishTemplate(
  mode: SharingMode,
  input: ShareInput,
  target?: BoardTemplate,
) {
  const endpoint = target ? path + "/" + encodeURIComponent(target.id) : path;
  return request<{ template: BoardTemplate; skipped: number }>(
    `${endpoint}?local=${mode === "local"}`,
    {
      method: target ? "PUT" : "POST",
      body: JSON.stringify({ ...input, revision: target?.revision }),
      cache: "no-store",
    },
  );
}

function version(mode: SharingMode, template: BoardTemplate) {
  return `?local=${mode === "local"}&revision=${template.revision}`;
}

export function copyTemplate(
  mode: SharingMode,
  template: BoardTemplate,
  signal: AbortSignal,
) {
  return request<TemplateCopy>(
    `${path}/${encodeURIComponent(template.id)}/copy${version(mode, template)}`,
    { method: "POST", cache: "no-store", signal },
  );
}

export function revokeTemplate(mode: SharingMode, template: BoardTemplate) {
  return request<void>(
    `${path}/${encodeURIComponent(template.id)}${version(mode, template)}`,
    { method: "DELETE", cache: "no-store" },
  );
}
